import config from './playwright.observability.config';

export default {
  ...config,
  testMatch: ['observability.spec.ts', 'diagnosticsExport.spec.ts'],
  outputDir: '/tmp/velorian-log7-browser',
};
