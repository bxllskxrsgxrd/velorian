import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { useAuthStore } from '../../stores/authStore';
import { ApiError } from '../../api/httpClient';
import { AdminGenerationTimelinePage } from '../../pages/AdminGenerationTimelinePage';
import { OwnerDiagnosticsExport } from './OwnerDiagnosticsExport';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

const api = vi.hoisted(() => ({ exportGenerationDiagnostics: vi.fn() }));
vi.mock('../../api/diagnosticsExportApi', () => ({ ...api, DIAGNOSTICS_FILENAME: 'velorian-diagnostics.json' }));
vi.mock('../../api/adminApi', () => ({ getGenerationTimeline: vi.fn().mockResolvedValue({
	run: { id: 'run-a', user_id: 'u1', status: 'completed', created_at: null, started_at: null, finished_at: null, model: null, provider: null },
	entries: [], sources: {}, completeness: { state: 'unknown', confirmed_event_loss: null, reasons: [] }, snapshot_at: null, causal_order: true, has_more: false,
}), getAdminGenerations: vi.fn().mockResolvedValue({ runs: [] }) }));

const owner = { id: 'owner', login: 'owner', email: 'synthetic@example.test', role: 'owner' as const };
const create = vi.fn(() => 'blob:synthetic-export');
const revoke = vi.fn();
const click = vi.fn();

beforeEach(() => {
	vi.clearAllMocks();
	useAuthStore.getState().setUser(owner);
	api.exportGenerationDiagnostics.mockResolvedValue(new Blob(['{"export_schema_version":1}'], { type: 'application/json' }));
	vi.stubGlobal('URL', Object.assign(class extends URL {}, { createObjectURL: create, revokeObjectURL: revoke }));
	vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) { click({ href: this.href, filename: this.download }); });
});
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });
function mount() { return render(<MemoryRouter initialEntries={['/admin/generations/run-a']}><Routes><Route path="/admin/generations/:runId" element={<AdminGenerationTimelinePage />} /></Routes></MemoryRouter>); }

it('offers the owner a pseudonymized JSON download using a safe fixed filename', async () => {
	mount();
	fireEvent.click(await screen.findByRole('button', { name: 'Экспорт диагностики' }));
	expect(api.exportGenerationDiagnostics).toHaveBeenCalledWith('run-a');
	await waitFor(() => expect(click).toHaveBeenCalledWith({ href: 'blob:synthetic-export', filename: 'velorian-diagnostics.json' }));
	expect(screen.getByText(/псевдоним/i)).toBeInTheDocument();
	await waitFor(() => expect(revoke).toHaveBeenCalledWith('blob:synthetic-export'), { timeout: 2000 });
});

it.each(['admin', 'user'] as const)('does not expose export to %s', (role) => {
	useAuthStore.getState().setUser({ ...owner, role });
	render(<OwnerDiagnosticsExport runId="run-a" />);
	expect(screen.queryByRole('button', { name: 'Экспорт диагностики' })).not.toBeInTheDocument();
	expect(api.exportGenerationDiagnostics).not.toHaveBeenCalled();
});

it('blocks repeat clicks while preparing the export', async () => {
	let resolve!: (blob: Blob) => void;
	api.exportGenerationDiagnostics.mockReturnValue(new Promise((done) => { resolve = done; }));
	mount();
	const button = await screen.findByRole('button', { name: 'Экспорт диагностики' });
	fireEvent.click(button); fireEvent.click(button);
	expect(button).toBeDisabled(); expect(button).toHaveAttribute('aria-busy', 'true');
	expect(api.exportGenerationDiagnostics).toHaveBeenCalledTimes(1);
	await act(async () => resolve(new Blob(['{}'])));
	expect(button).toBeEnabled();
});

it.each([403, 404, 503])('shows a safe preparation error for HTTP %s and permits explicit retry', async (status) => {
	api.exportGenerationDiagnostics.mockRejectedValueOnce(new ApiError('SECURITY_AUDIT_UNAVAILABLE', status, undefined, 'PRIVATE_EXCEPTION'));
	mount();
	fireEvent.click(await screen.findByRole('button', { name: 'Экспорт диагностики' }));
	await screen.findByRole('alert');
	expect(screen.queryByText(/PRIVATE_EXCEPTION/)).not.toBeInTheDocument();
	expect(click).not.toHaveBeenCalled();
	fireEvent.click(screen.getByRole('button', { name: 'Экспорт диагностики' }));
	await waitFor(() => expect(click).toHaveBeenCalledTimes(1));
});

it('ignores a late export after switching the signed-in account', async () => {
	let resolve!: (blob: Blob) => void;
	api.exportGenerationDiagnostics.mockReturnValue(new Promise((done) => { resolve = done; }));
	mount();
	fireEvent.click(await screen.findByRole('button', { name: 'Экспорт диагностики' }));
	act(() => useAuthStore.getState().setUser({ ...owner, id: 'new-owner' }));
	await act(async () => resolve(new Blob(['{}'])));
	expect(click).not.toHaveBeenCalled();
});

it('ignores the response after leaving the generation page', async () => {
	let resolve!: (blob: Blob) => void;
	api.exportGenerationDiagnostics.mockReturnValue(new Promise((done) => { resolve = done; }));
	const view = mount();
	fireEvent.click(await screen.findByRole('button', { name: 'Экспорт диагностики' }));
	view.unmount();
	await act(async () => resolve(new Blob(['{}'])));
	expect(click).not.toHaveBeenCalled();
});

it('releases the busy indicator when the same account identity is refreshed', async () => {
	let resolve!: (blob: Blob) => void;
	api.exportGenerationDiagnostics.mockReturnValue(new Promise((done) => { resolve = done; }));
	render(<OwnerDiagnosticsExport runId="run-a" />);
	const button = await screen.findByRole('button', { name: 'Экспорт диагностики' });
	fireEvent.click(button);
	act(() => useAuthStore.getState().setUser({ ...owner }));
	await act(async () => resolve(new Blob(['{}'])));
	expect(click).not.toHaveBeenCalled();
	expect(button).toBeEnabled();
});

it('does not download an old run after the export target changes', async () => {
	let resolve!: (blob: Blob) => void;
	api.exportGenerationDiagnostics.mockReturnValue(new Promise((done) => { resolve = done; }));
	const view = render(<OwnerDiagnosticsExport runId="run-a" />);
	fireEvent.click(screen.getByRole('button', { name: 'Экспорт диагностики' }));
	view.rerender(<OwnerDiagnosticsExport runId="run-b" />);
	await act(async () => resolve(new Blob(['{}'])));
	expect(click).not.toHaveBeenCalled();
	expect(screen.getByRole('button', { name: 'Экспорт диагностики' })).toBeEnabled();
});

it('ends the local session for a current export 401', async () => {
	api.exportGenerationDiagnostics.mockRejectedValue(new ApiError('AUTH_REQUIRED', 401));
	mount();
	fireEvent.click(await screen.findByRole('button', { name: 'Экспорт диагностики' }));
	await waitFor(() => expect(useAuthStore.getState().user).toBeNull());
	expect(click).not.toHaveBeenCalled();
});
