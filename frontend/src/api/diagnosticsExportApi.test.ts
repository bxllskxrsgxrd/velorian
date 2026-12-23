import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { exportGenerationDiagnostics } from './diagnosticsExportApi';
import { setCsrfToken } from './httpClient';

const fetchMock = vi.fn();
beforeEach(() => { setCsrfToken(null); vi.stubGlobal('fetch', fetchMock); fetchMock.mockReset(); });
afterEach(() => vi.unstubAllGlobals());

it('uses the existing credentialed CSRF transport for the exact POST export route', async () => {
	fetchMock.mockResolvedValueOnce(Response.json({ csrfToken: 'synthetic-csrf' }))
		.mockResolvedValueOnce(new Response('{"export_schema_version":1}', { headers: { 'Content-Type': 'application/json' } }));
	const blob = await exportGenerationDiagnostics('a/b');
	expect(blob.type).toBe('application/json');
	expect(fetchMock.mock.calls[0][0]).toBe('/api/auth/csrf');
	expect(fetchMock.mock.calls[1]).toEqual(['/api/admin/generation-runs/a%2Fb/diagnostics/export', expect.objectContaining({
		method: 'POST', credentials: 'include', headers: expect.objectContaining({ 'X-CSRF-Token': 'synthetic-csrf' }),
	})]);
});

it.each([401, 403, 404, 503])('does not turn HTTP %s into a downloadable file', async (status) => {
	setCsrfToken('synthetic');
	fetchMock.mockResolvedValue(Response.json({ error: { code: 'SECURITY_AUDIT_UNAVAILABLE' } }, { status }));
	await expect(exportGenerationDiagnostics('run-a')).rejects.toMatchObject({ status });
});

it.each([['text/html', '{}'], ['application/json', 'x'.repeat(524289)]])('rejects an invalid attachment (%s)', async (type, body) => {
	setCsrfToken('synthetic');
	fetchMock.mockResolvedValue(new Response(body, { headers: { 'Content-Type': type } }));
	await expect(exportGenerationDiagnostics('run-a')).rejects.toMatchObject({ code: 'DIAGNOSTICS_EXPORT_UNAVAILABLE' });
});
