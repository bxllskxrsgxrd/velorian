import config from '../vite.config';

// Dedicated P.9 proxy: never use the application's server on port 8000.
export default {
	...config,
	envDir: false,
	server: { proxy: { '/api': { target: 'http://127.0.0.1:8019', changeOrigin: true } } },
};
