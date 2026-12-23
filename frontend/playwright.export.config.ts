import config from './playwright.observability.config';

export default { ...config, testMatch: 'diagnosticsExport.spec.ts', outputDir: '/tmp/velorian-log52-browser' };
