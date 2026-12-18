import { afterEach, describe, expect, it, vi } from 'vitest';
import { createConversation, listConversations, loadAttachmentFile, resumeGeneration, stopGeneration, streamChat } from './chatApi';
import { setCsrfToken } from './httpClient';

afterEach(() => vi.restoreAllMocks());

it('requests only ordinary conversations for the sidebar', async () => {
	const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(async () => new Response(JSON.stringify({ conversations: [] }), { status: 200 }));
	await listConversations({ unassigned: true });
	expect(fetchMock.mock.calls[0][0]).toBe('/api/conversations?unassigned=true');
	const controller = new AbortController();
	await listConversations({ signal: controller.signal });
	expect(fetchMock.mock.calls[1][0]).toBe('/api/conversations');
	expect(fetchMock.mock.calls[1][1]?.signal).toBe(controller.signal);
});

describe('streamChat', () => {
	it('parses NDJSON events split across network chunks', async () => {
		setCsrfToken('test-csrf');
		const encoder = new TextEncoder();
		const body = new ReadableStream({
			start(controller) {
				controller.enqueue(encoder.encode('{"type":"delta","content":"При"'));
				controller.enqueue(encoder.encode('}\n{"type":"delta","content":"вет"}\n{"type":"done","messageId":"a"}\n'));
				controller.close();
			},
		});
		vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(body, { status: 200 }));
		const events: string[] = [];
		await streamChat({
			conversationId: 'c',
			signal: new AbortController().signal,
			onEvent: (event) => events.push(event.type),
		});
		expect(events).toEqual(['delta', 'delta', 'done']);
	});

	it('adds CSRF and request correlation headers to mutations', async () => {
		setCsrfToken('csrf-value');
		const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(JSON.stringify({ conversation: { id: 'c', title: 'Чат', createdAt: '', updatedAt: '' } }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
		await createConversation('Чат');
		expect(fetchMock).toHaveBeenCalledWith('/api/conversations', expect.objectContaining({
			method: 'POST',
			headers: expect.objectContaining({ 'X-CSRF-Token': 'csrf-value', 'X-Request-ID': expect.any(String) }),
		}));
	});

	it('sends knowledge search as an implementation-independent search mode', async () => {
		setCsrfToken('test-csrf');
		const encoder = new TextEncoder();
		const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(new ReadableStream({ start(controller) { controller.enqueue(encoder.encode('{"type":"done","messageId":"a"}\n')); controller.close(); } }), { status: 200 }));
		await streamChat({ conversationId: 'c', searchMode: 'knowledge', signal: new AbortController().signal, onEvent: vi.fn() });
		const body = fetchMock.mock.calls[0][1]?.body as FormData;
		expect(body.get('search_mode')).toBe('knowledge');
		expect(body.has('userId')).toBe(false);
	});
});

describe('resumable generation API', () => {
	it('parses a reconnect snapshot followed by sequenced deltas', async () => {
		const encoder = new TextEncoder();
		const body = new ReadableStream({
			start(controller) {
				controller.enqueue(encoder.encode(
					'{"type":"snapshot","generationRunId":"run","assistantMessageId":"assistant","sequence":3,"status":"running","content":"Part"}\n' +
					'{"type":"delta","generationRunId":"run","sequence":4,"content":"ial"}\n',
				));
				controller.close();
			},
		});
		vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(body, { status: 200 }));
		const events: string[] = [];
		await resumeGeneration({
			runId: 'run', conversationId: 'conversation', assistantMessageId: 'assistant',
			signal: new AbortController().signal,
			onEvent: (event) => events.push(`${event.type}:${'sequence' in event ? event.sequence : ''}`),
		});
		expect(events).toEqual(['snapshot:3', 'delta:4']);
	});

	it('sends an authenticated mutation for explicit Stop', async () => {
		setCsrfToken('stop-csrf');
		const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(
			JSON.stringify({ generation: { status: 'stopped' } }),
			{ status: 200, headers: { 'Content-Type': 'application/json' } },
		));
		expect(await stopGeneration('assistant')).toBe('stopped');
		expect(fetchMock).toHaveBeenCalledWith('/api/messages/assistant/stop-generation', expect.objectContaining({
			method: 'POST',
			headers: expect.objectContaining({ 'X-CSRF-Token': 'stop-csrf' }),
		}));
	});
});

describe('loadAttachmentFile', () => {
	it('reuses inline generated content without downloading the attachment', async () => {
		const fetchMock = vi.spyOn(globalThis, 'fetch');
		const file = await loadAttachmentFile({
			id: 'generated-inline', name: 'poem.txt', size: 20, type: 'text/plain', url: '/file', isImage: false,
			content: 'Тихий шёпот осени',
		});

		expect(await file.text()).toBe('Тихий шёпот осени');
		expect(fetchMock).not.toHaveBeenCalled();
	});

	it('downloads the selected attachment when only metadata is available', async () => {
		vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('Тихий шёпот осени', {
			status: 200,
			headers: { 'Content-Type': 'text/plain' },
		}));
		const file = await loadAttachmentFile({
			id: 'generated-stored', name: 'poem.txt', size: 20, type: 'text/plain', url: '/file', isImage: false,
		});

		expect(file.name).toBe('poem.txt');
		expect(await file.text()).toBe('Тихий шёпот осени');
		expect(fetch).toHaveBeenCalledWith('/api/attachments/generated-stored', expect.objectContaining({ credentials: 'include' }));
	});
});
