import { defineConfig, devices } from '@playwright/test';

/**
 * Build first. `stub.spec.ts` runs against `vite preview` with the API stubbed and the production CSP.
 * `live.spec.ts` runs against tools/demo_server.py (the real API serving dist/), which starts when
 * PROOFMERGE_TEST_ADMIN_URL names a disposable PostgreSQL server and is skipped otherwise.
 * PROOFMERGE_PYTHON selects the interpreter.
 */
export const STUB_URL = 'http://127.0.0.1:4178';
export const LIVE_URL = 'http://127.0.0.1:8787';

const python = process.env['PROOFMERGE_PYTHON'] ?? 'python';
const live = Boolean(process.env['PROOFMERGE_TEST_ADMIN_URL']);

export default defineConfig({
  testDir: 'e2e',
  workers: 2,
  timeout: 60_000,
  expect: { timeout: 10_000 },
  reporter: [['list']],
  use: { baseURL: STUB_URL, trace: 'retain-on-failure' },
  projects: [375, 768, 1440].map((width) => ({
    name: String(width),
    use: { ...devices['Desktop Chrome'], viewport: { width, height: 900 } },
  })),
  webServer: [
    {
      command: 'npx vite preview --host 127.0.0.1 --port 4178 --strictPort',
      url: STUB_URL,
      reuseExistingServer: false,
      timeout: 120_000,
    },
    ...(live
      ? [{
          command: `"${python}" tools/demo_server.py --port 8787`,
          cwd: '../..',
          url: `${LIVE_URL}/healthz`,
          reuseExistingServer: true,
          timeout: 180_000,
          env: { PYTHONDONTWRITEBYTECODE: '1' },
        }]
      : []),
  ],
});
