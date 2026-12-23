import { defineConfig } from '@playwright/test';

export default defineConfig({
	testDir: './e2e', testMatch: 'observability.spec.ts', workers: 1, retries: 0, reporter: 'list',
	outputDir: '/tmp/velorian-log51-browser',
	use: { baseURL: 'http://127.0.0.1:4175', headless: true, trace: 'retain-on-failure' },
	webServer: { command: 'npm run preview -- --config e2e/observability.vite.config.ts --host 127.0.0.1 --port 4175 --strictPort', url: 'http://127.0.0.1:4175', reuseExistingServer: false },
});
