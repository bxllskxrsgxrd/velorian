import config from './vitest.config';

// Final acceptance must not inherit developer dotenv values.
export default { ...config, envDir: false };
