import AxeBuilder from '@axe-core/playwright';
import { expect, test as base, type Page, type Route } from '@playwright/test';

export interface Watch {
  /** Console errors, uncaught exceptions and CSP violations seen on the page. */
  problems: string[];
  /** Statuses a test provokes on purpose; the browser logs each as a console error. */
  allow: (...statuses: number[]) => void;
}

export async function watchPage(page: Page): Promise<Watch> {
  const problems: string[] = [];
  const allowed = new Set<number>();
  await page.addInitScript(() => {
    document.addEventListener('securitypolicyviolation', (event) => {
      console.error(`CSP violation: ${event.violatedDirective} ${event.blockedURI}`);
    });
  });
  page.on('console', (message) => {
    if (message.type() !== 'error') return;
    const status = /status of (\d{3})/.exec(message.text())?.[1];
    if (status && allowed.has(Number(status))) return;
    problems.push(message.text());
  });
  page.on('pageerror', (error) => problems.push(error.message));
  return { problems, allow: (...statuses) => statuses.forEach((status) => allowed.add(status)) };
}

export const test = base.extend<{ watch: Watch }>({
  watch: [
    async ({ page }, use) => {
      const watch = await watchPage(page);
      await use(watch);
      expect(watch.problems, 'console errors and CSP violations').toEqual([]);
    },
    { auto: true },
  ],
});

export function json(route: Route, body: unknown, status = 200, headers: Record<string, string> = {}) {
  return route.fulfill({
    status,
    contentType: status < 400 ? 'application/json' : 'application/problem+json',
    headers,
    body: JSON.stringify(body),
  });
}

export function problem(route: Route, status: number, code: string, extra: Record<string, unknown> = {}) {
  return json(route, { type: 'about:blank', title: 'x', status, detail: 'Server detail.', code, trace_id: 'trace-1', ...extra }, status);
}

/** No serious accessibility findings, and no sideways scrolling of the page. */
export async function audit(page: Page, label: string): Promise<void> {
  const result = await new AxeBuilder({ page }).withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa']).analyze();
  expect(
    result.violations.map((violation) => `${violation.id}: ${violation.nodes.map((node) => node.target.join(' ')).join(', ')}`),
    `axe on ${label}`,
  ).toEqual([]);
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  expect(overflow, `horizontal overflow on ${label}`).toBeLessThanOrEqual(0);
}
