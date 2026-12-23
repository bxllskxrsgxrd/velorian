import { apiFetch, ApiError } from './httpClient';

export const DIAGNOSTICS_FILENAME = 'velorian-diagnostics.json';

export async function exportGenerationDiagnostics(runId: string): Promise<Blob> {
	const response = await apiFetch(`/admin/generation-runs/${encodeURIComponent(runId)}/diagnostics/export`, { method: 'POST' });
	if (response.headers.get('Content-Type')?.split(';')[0] !== 'application/json') throw new ApiError('DIAGNOSTICS_EXPORT_UNAVAILABLE', 503);
	const blob = await response.blob();
	if (!blob.size || blob.size > 512 * 1024) throw new ApiError('DIAGNOSTICS_EXPORT_UNAVAILABLE', 503);
	return blob;
}
