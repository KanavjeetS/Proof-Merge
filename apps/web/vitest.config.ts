import { defineConfig } from 'vitest/config';

// One thread at a time: jsdom is slow to start on a small machine and only the hook tests need it.
export default defineConfig({ test: { include: ['test/**/*.test.ts'], pool: 'threads', maxWorkers: 1 } });
