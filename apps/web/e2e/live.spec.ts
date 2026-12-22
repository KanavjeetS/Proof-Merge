/** Main journeys against the real API (tools/demo_server.py), with the CSP the API itself sends. */
import { expect, type Page } from '@playwright/test';
import { LIVE_URL } from '../playwright.config';
import { audit, test } from './harness';

const SHOTS = process.env['PROOFMERGE_SHOTS'];
test.skip(!process.env['PROOFMERGE_TEST_ADMIN_URL'], 'needs tools/demo_server.py');
test.use({ baseURL: LIVE_URL, actionTimeout: 15_000 });

interface Ids {
  repository: string;
  empty_repository: string;
  runs: Record<string, string>;
}

async function signIn(page: Page, role = 'owner'): Promise<Ids> {
  await page.goto(`/demo/sign-in?as=${role}`);
  const ids = (await (await page.request.get('/demo/ids')).json()) as Ids;
  // PR 482 also has a superseded run, so ask the API which of its runs completed.
  if (role !== 'stranger' && role !== 'finance') {
    const list = await page.request.get(`/v1/repos/${ids.repository}/runs?pull=482&state=complete`);
    ids.runs['failed'] = ((await list.json()) as { items: { id: string }[] }).items[0]!.id;
    ids.runs['superseded'] = ((await (await page.request.get(`/v1/repos/${ids.repository}/runs?state=superseded`)).json()) as { items: { id: string }[] }).items[0]!.id;
  }
  return ids;
}

async function settled(page: Page) {
  await expect(page.getByRole('heading', { level: 1 })).toBeVisible();
  await expect(page.locator('.loading')).toHaveCount(0);
}

async function visit(page: Page, path: string) {
  await page.goto(path);
  await settled(page);
}

for (const scheme of ['light', 'dark'] as const) {
  test(`seeded routes and states are accessible and fit, ${scheme}`, async ({ page }, info) => {
    test.setTimeout(400_000);
    await page.emulateMedia({ colorScheme: scheme, reducedMotion: 'reduce' });
    const ids = await signIn(page);
    const repo = ids.repository;
    const paths: [string, string][] = [
      ['home', '/'],
      ['runs', `/repos/${repo}`],
      ['setup', `/setup?repo_id=${repo}`],
      ['setup-empty', `/setup?repo_id=${ids.empty_repository}`],
      ['runs-empty', `/repos/${ids.empty_repository}`],
      ['cost', `/repos/${repo}/cost`],
      ['settings', `/repos/${repo}/settings`],
      ['audit', `/audit?repo_id=${repo}`],
      ...Object.entries(ids.runs).map(([name, id]): [string, string] => [`run-${name}`, `/runs/${id}`]),
    ];
    for (const [name, path] of paths) {
      await visit(page, path);
      if (SHOTS) await page.screenshot({ path: `${SHOTS}/live-${name}-${info.project.name}-${scheme}.png`, fullPage: true });
      await audit(page, `${name} ${scheme}`);
    }
    for (const name of ['failed', 'duplicate']) {
      await visit(page, `/runs/${ids.runs[name]}`);
      await page.getByRole('link', { name: /Open the largest confirmed change/ }).click();
      await expect(page.locator('.trace').first()).toBeVisible();
      if (SHOTS) await page.screenshot({ path: `${SHOTS}/live-finding-${name}-${info.project.name}-${scheme}.png`, fullPage: true });
      await audit(page, `finding ${name} ${scheme}`);
    }
  });
}

test('the failing run leads with the change and offers the replay command', async ({ page }) => {
  const ids = await signIn(page);
  await visit(page, `/runs/${ids.runs['failed']}`);
  await expect(page.getByRole('heading', { level: 1 })).toHaveText('Head runs 101 reads where base runs 1 on orders-100');
  await page.getByRole('link', { name: /Open the largest confirmed change/ }).click();
  await expect(page.locator('pre')).toHaveText('proofmerge compare --demo --case orders-100');
  await expect(page.getByText(/Lanes first differ/)).toBeVisible();
});

test('a replay is followed by polling until it completes, and the audit log records it', async ({ page }, info) => {
  test.skip(info.project.name !== '1440', 'changes shared data');
  const ids = await signIn(page, 'maintainer');
  const parent = ids.runs['small_failure']!;
  await visit(page, `/runs/${parent}`);
  await page.getByRole('button', { name: 'Replay this run' }).click();
  await expect(page).not.toHaveURL(new RegExp(parent));
  await expect(page.getByRole('button', { name: 'Cancel run' })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Replay this run' })).toBeVisible({ timeout: 40_000 });
  await expect(page.getByTestId('announcer')).not.toHaveText('');
  await signIn(page);
  await visit(page, `/audit?repo_id=${ids.repository}`);
  await expect(page.getByRole('cell', { name: 'run.replayed' }).first()).toBeVisible();
});

test('saving a policy sends If-Match, and a second editor sees the conflict', async ({ page, context, watch }, info) => {
  test.skip(info.project.name !== '1440', 'changes shared data');
  watch.allow(409);
  const ids = await signIn(page);
  const path = `/repos/${ids.repository}/settings`;
  await visit(page, path);
  const other = await context.newPage();
  await visit(other, path);
  const maximum = (target: Page) => target.getByRole('group', { name: 'SQL reads per request' }).getByLabel('Maximum');
  const save = async (target: Page, value: string) => {
    await maximum(target).fill(value);
    await target.getByRole('button', { name: 'Preview changes' }).click();
    await target.getByRole('button', { name: 'Save new policy version' }).click();
  };
  // Differ from whatever is approved, so a rerun against the same server still has a change to save.
  const current = Number(await maximum(page).inputValue());
  await save(other, String(current + 1));
  await expect(other.getByText(/Saved as version/)).toBeVisible();
  await save(page, String(current + 2));
  await expect(page.getByRole('region', { name: 'Conflicting policy version' })).toBeVisible();
  await expect(maximum(page)).toHaveValue(String(current + 2));
});

test('roles: finance sees cost only, a stranger sees nothing', async ({ page, watch }) => {
  watch.allow(404);
  const ids = await signIn(page, 'finance');
  await visit(page, `/repos/${ids.repository}/cost`);
  await expect(page.getByRole('navigation', { name: 'Repository' }).getByRole('link')).toHaveText(['Cost']);
  await page.goto(`/runs/${ids.runs['failed']}`);
  await expect(page.getByRole('alert')).toContainText('no access');
  await signIn(page, 'stranger');
  await page.goto(`/repos/${ids.repository}`);
  await expect(page.getByRole('alert')).toContainText('no access');
});

test('signing out returns to the sign-in screen', async ({ page, watch }) => {
  watch.allow(401);
  await signIn(page, 'reader');
  await page.getByRole('button', { name: 'Sign out' }).click();
  await expect(page.getByRole('link', { name: 'Sign in with GitHub' })).toBeVisible();
});
