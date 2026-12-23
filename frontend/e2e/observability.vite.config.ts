import config from '../vite.config.ts';

// LOG.5.1 acceptance uses synthetic intercepted API responses. No .env or application proxy.
export default { ...config, envDir: false, server: { host: '127.0.0.1', port: 4175, strictPort: true, proxy: {} } };
