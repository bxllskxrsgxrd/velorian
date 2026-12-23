import asyncio
import json
import logging
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass, field

from sqlalchemy import select

from app.core.config import settings
from app.core.errors import AppError
from app.core.database import SessionLocal
from app.core.models import GenerationRun, GenerationRunStatus
from app.core.observability import log_technical_event
from app.core.diagnostic_context import DiagnosticContext, bind_entities, capture_context, current_context, diagnostic_scope
from app.core.agent_diagnostics import emit


logger = logging.getLogger("velorian")
GENERATION_EVENT_QUEUE_SIZE = 128
GENERATION_CANCEL_GRACE_SECONDS = 1.0

GenerationEvent = bytes | None
GenerationPublisher = Callable[[bytes], None]
GenerationWorker = Callable[[GenerationPublisher, Callable[[], GenerationRunStatus]], Awaitable[None]]


def _log_interrupted_generation_runs(run_ids: list[str]) -> None:
	if not run_ids:
		return
	with SessionLocal() as db:
		runs = list(db.scalars(select(GenerationRun).where(GenerationRun.id.in_(run_ids))))
	for run in runs:
		log_technical_event(
			"warning", "GENERATION_INTERRUPTED", correlation_id=run.correlation_id,
			run_id=run.id, provider=run.provider, model=run.model,
			status=run.status.value, latency_ms=None,
		)


@dataclass
class _GenerationRequestLock:
	lock: asyncio.Lock = field(default_factory=asyncio.Lock)
	users: int = 0


@dataclass
class _ManagedGeneration:
	task: asyncio.Task[None] | None = None
	subscribers: set[asyncio.Queue[GenerationEvent]] = field(default_factory=set)
	cancel_status: GenerationRunStatus = GenerationRunStatus.INTERRUPTED
	assistant_message_id: str | None = None
	sequence: int = 0
	content: str = ""
	status: GenerationRunStatus = GenerationRunStatus.RUNNING
	error_code: str | None = None
	request_id: str | None = None
	overflow_reported: bool = False
	diagnostic_context: DiagnosticContext | None = None


@dataclass(eq=False)
class _GenerationAdmission:
	user_id: str
	transferred: bool = False


class GenerationTaskManager:
	"""In-process task ownership for the supported single-backend-worker mode."""

	def __init__(self) -> None:
		self._active: dict[str, _ManagedGeneration] = {}
		self._admissions: set[_GenerationAdmission] = set()
		self._request_locks: dict[tuple[str, str], _GenerationRequestLock] = {}
		self._preparing_conversations: set[tuple[str, str]] = set()
		# Bounded diagnostic receipts only; never used to authorize, deduplicate or restart work.
		self._diagnostic_contexts: OrderedDict[str, DiagnosticContext] = OrderedDict()

	def bind_diagnostic_context(self, run_id: str, user_id: str, conversation_id: str,
		project_id: str | None = None, *, persisted_run: GenerationRun | None = None) -> DiagnosticContext | None:
		"""Call only after the existing DB ownership/scope checks, with confirmed server IDs."""
		current = current_context()
		if current is None:
			return None
		# Reuse the endpoint's authorized ORM snapshot; no diagnostic SQL on the event loop.
		if persisted_run is not None and (persisted_run.id != run_id or persisted_run.user_id != user_id
			or persisted_run.conversation_id != conversation_id):
			return None
		root = getattr(persisted_run, 'diagnostic_correlation_id', None)
		if root is not None:
			try:
				context = bind_entities(correlation_id=root, generation_run_id=run_id,
					user_id=user_id, conversation_id=conversation_id, project_id=project_id)
			except ValueError:
				context = None
			if context is not None:
				self._remember_diagnostic_context(run_id, context)
				return context
		managed = self._active.get(run_id)
		previous = (managed.diagnostic_context if managed else None) or self._diagnostic_contexts.get(run_id)
		same_scope = previous is not None and previous.user_id == user_id and previous.conversation_id in {None, conversation_id}
		context = bind_entities(correlation_id=previous.correlation_id if same_scope else current.correlation_id,
			generation_run_id=run_id, user_id=user_id, conversation_id=conversation_id,
			project_id=project_id if project_id is not None else previous.project_id if same_scope else None)
		if previous is None or same_scope:
			self._remember_diagnostic_context(run_id, context)
		return context

	def _remember_diagnostic_context(self, run_id: str, context: DiagnosticContext | None) -> None:
		if context is None:
			return
		self._diagnostic_contexts[run_id] = context
		self._diagnostic_contexts.move_to_end(run_id)
		while len(self._diagnostic_contexts) > 1024:
			self._diagnostic_contexts.popitem(last=False)

	@contextmanager
	def admit(self, user_id: str):
		started=time.perf_counter()
		if len(self._admissions) >= settings.max_active_generations:
			emit('GENERATION_ADMISSION',status='denied',error_code='AI_GENERATION_LIMIT',admission_ms=(time.perf_counter()-started)*1000)
			raise AppError(429, "AI_GENERATION_LIMIT", "Все слоты генерации заняты; повторите позже")
		if sum(slot.user_id == user_id for slot in self._admissions) >= settings.max_active_generations_per_user:
			emit('GENERATION_ADMISSION',status='denied',error_code='AI_USER_GENERATION_LIMIT',admission_ms=(time.perf_counter()-started)*1000)
			raise AppError(429, "AI_USER_GENERATION_LIMIT", "У вас уже выполняется генерация")
		slot = _GenerationAdmission(user_id)
		self._admissions.add(slot)
		emit('GENERATION_ADMISSION',status='granted',admission_ms=(time.perf_counter()-started)*1000)
		try:
			yield slot
		finally:
			if not slot.transferred:
				self._admissions.discard(slot)

	@contextmanager
	def preparing_conversation(self, user_id: str, conversation_id: str):
		"""Account for admitted startup before a GenerationRun/task exists."""
		key = (user_id, conversation_id)
		self._preparing_conversations.add(key)
		try:
			yield
		finally:
			self._preparing_conversations.discard(key)

	def is_preparing_conversation(self, user_id: str, conversation_id: str) -> bool:
		return (user_id, conversation_id) in self._preparing_conversations

	def live_run_ids(self) -> tuple[str, ...]:
		return tuple(run_id for run_id in self._active if self.has_task(run_id))

	@asynccontextmanager
	async def serialize_request(self, user_id: str, idempotency_key: str) -> AsyncIterator[None]:
		"""Serialize preparation of duplicate deliveries in the supported single-worker process."""
		key = (user_id, idempotency_key)
		gate = self._request_locks.setdefault(key, _GenerationRequestLock())
		gate.users += 1
		try:
			async with gate.lock:
				yield
		finally:
			gate.users -= 1
			if gate.users == 0:
				self._request_locks.pop(key, None)

	@staticmethod
	def _event_payload(event: bytes) -> dict[str, object] | None:
		try:
			payload = json.loads(event)
		except (TypeError, json.JSONDecodeError):
			return None
		return payload if isinstance(payload, dict) else None

	def serialize_conversation(self, user_id: str, conversation_id: str):
		"""Hold startup/recovery/Stop serialization through registration, not streaming."""
		return self.serialize_request(user_id, f"conversation:{conversation_id}")

	@staticmethod
	def _event_bytes(payload: dict[str, object]) -> bytes:
		return (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")

	@staticmethod
	def _clear_queue(queue: asyncio.Queue[GenerationEvent]) -> None:
		while not queue.empty():
			with suppress(asyncio.QueueEmpty):
				queue.get_nowait()

	def _snapshot_payload(self, run_id: str, managed: _ManagedGeneration) -> dict[str, object]:
		return {
			"type": "snapshot",
			"generationRunId": run_id,
			"assistantMessageId": managed.assistant_message_id,
			"sequence": managed.sequence,
			"status": managed.status.value,
			"content": managed.content,
			"errorCode": managed.error_code,
			"requestId": managed.request_id,
		}

	def snapshot(self, run_id: str) -> dict[str, object] | None:
		managed = self._active.get(run_id)
		return self._snapshot_payload(run_id, managed) if managed is not None else None

	@staticmethod
	def _report_overflow(run_id: str, managed: _ManagedGeneration) -> None:
		if managed.overflow_reported:
			return
		managed.overflow_reported = True
		with diagnostic_scope(managed.diagnostic_context):
			log_technical_event("warning", "GENERATION_SUBSCRIBER_OVERFLOW", run_id=run_id,
				correlation_id=managed.request_id, sequence=managed.sequence,
				partial_chars=len(managed.content))

	def _publish(self, run_id: str, event: GenerationEvent) -> None:
		managed = self._active.get(run_id)
		if managed is None:
			return
		if event is None:
			for queue in tuple(managed.subscribers):
				if queue.full():
					self._report_overflow(run_id, managed)
					self._clear_queue(queue)
					queue.put_nowait(self._event_bytes(self._snapshot_payload(run_id, managed)))
				queue.put_nowait(None)
			return
		payload = self._event_payload(event)
		if payload is not None:
			event_type = payload.get("type")
			if event_type == "delta" and isinstance(payload.get("content"), str):
				managed.sequence += 1
				managed.content += str(payload["content"])
				payload["sequence"] = managed.sequence
				payload["generationRunId"] = run_id
				event = self._event_bytes(payload)
			elif event_type == "done":
				managed.status = GenerationRunStatus.COMPLETED
				message = payload.get("message")
				if isinstance(message, dict) and isinstance(message.get("content"), str):
					managed.content = str(message["content"])
				payload["sequence"] = managed.sequence
				payload["generationRunId"] = run_id
				event = self._event_bytes(payload)
			elif event_type == "error":
				code = payload.get("code")
				managed.error_code = str(code) if isinstance(code, str) else None
				request_id = payload.get("requestId")
				managed.request_id = str(request_id) if isinstance(request_id, str) else None
				managed.status = (
					GenerationRunStatus.STOPPED if code == "GENERATION_STOPPED"
					else GenerationRunStatus.INTERRUPTED if code == "GENERATION_INTERRUPTED"
					else GenerationRunStatus.FAILED
				)
				payload["sequence"] = managed.sequence
				payload["generationRunId"] = run_id
				event = self._event_bytes(payload)
		for queue in tuple(managed.subscribers):
			if queue.full():
				self._report_overflow(run_id, managed)
				self._clear_queue(queue)
				queue.put_nowait(self._event_bytes(self._snapshot_payload(run_id, managed)))
				if payload is not None and payload.get("type") == "delta":
					continue
			queue.put_nowait(event)

	def start(
		self,
		run_id: str,
		worker: GenerationWorker,
		*,
		assistant_message_id: str | None = None,
		request_id: str | None = None,
		admission: _GenerationAdmission | None = None,
	) -> asyncio.Queue[GenerationEvent]:
		managed = self._active.get(run_id)
		if managed is not None:
			return self.subscribe(run_id)
		context = capture_context()
		managed = _ManagedGeneration(assistant_message_id=assistant_message_id, request_id=request_id,
			diagnostic_context=context)
		self._remember_diagnostic_context(run_id, context)
		queue: asyncio.Queue[GenerationEvent] = asyncio.Queue(maxsize=GENERATION_EVENT_QUEUE_SIZE)
		managed.subscribers.add(queue)
		self._active[run_id] = managed

		async def run_scoped() -> None:
			with diagnostic_scope(context):
				await run()

		async def run() -> None:
			try:
				await worker(
					lambda event: self._publish(run_id, event),
					lambda: managed.cancel_status,
				)
			finally:
				self._publish(run_id, None)
				managed.task = None
				if not managed.subscribers:
					self._active.pop(run_id, None)

		managed.task = asyncio.create_task(run_scoped(), name=f"generation:{run_id}")
		if admission is not None:
			admission.transferred = True
			managed.task.add_done_callback(lambda _task: self._admissions.discard(admission))
		return queue

	def subscribe(self, run_id: str) -> asyncio.Queue[GenerationEvent]:
		managed = self._active.get(run_id)
		if managed is None or managed.task is None:
			raise KeyError(run_id)
		queue: asyncio.Queue[GenerationEvent] = asyncio.Queue(maxsize=GENERATION_EVENT_QUEUE_SIZE)
		managed.subscribers.add(queue)
		return queue

	def subscribe_with_snapshot(self, run_id: str) -> tuple[asyncio.Queue[GenerationEvent], bytes]:
		managed = self._active.get(run_id)
		if managed is None or managed.task is None:
			raise KeyError(run_id)
		queue: asyncio.Queue[GenerationEvent] = asyncio.Queue(maxsize=GENERATION_EVENT_QUEUE_SIZE)
		managed.subscribers.add(queue)
		return queue, self._event_bytes(self._snapshot_payload(run_id, managed))

	def unsubscribe(self, run_id: str, queue: asyncio.Queue[GenerationEvent]) -> None:
		managed = self._active.get(run_id)
		if managed is None:
			return
		managed.subscribers.discard(queue)
		if managed.task is None and not managed.subscribers:
			self._active.pop(run_id, None)

	def has_task(self, run_id: str) -> bool:
		managed = self._active.get(run_id)
		return managed is not None and managed.task is not None and not managed.task.done()

	async def cancel(self, run_id: str, status: GenerationRunStatus) -> bool:
		managed = self._active.get(run_id)
		if managed is None or managed.task is None or managed.task.done():
			return False
		managed.cancel_status = status
		managed.task.cancel()
		done, _pending = await asyncio.wait({managed.task}, timeout=GENERATION_CANCEL_GRACE_SECONDS)
		if not done:
			logger.warning("Generation task did not acknowledge cancellation before grace timeout: run_id=%s", run_id)
		return True

	async def shutdown(self, *, grace_seconds: float = GENERATION_CANCEL_GRACE_SECONDS) -> None:
		tasks: list[asyncio.Task[None]] = []
		for run_id, managed in tuple(self._active.items()):
			if managed.task is None or managed.task.done():
				continue
			with diagnostic_scope(managed.diagnostic_context):
				log_technical_event("warning", "GENERATION_SHUTDOWN_REQUESTED", run_id=run_id,
					correlation_id=managed.request_id, sequence=managed.sequence,
					partial_chars=len(managed.content), error_stage="shutdown")
			managed.cancel_status = GenerationRunStatus.INTERRUPTED
			managed.task.cancel()
			tasks.append(managed.task)
		if tasks:
			done, pending = await asyncio.wait(tasks, timeout=grace_seconds)
			for task in done:
				with suppress(asyncio.CancelledError, Exception):
					task.result()
			if pending:
				logger.warning("Generation tasks still pending during shutdown: count=%s", len(pending))
				# A task waiting on SQL still owns its transaction. It will finalize
				# after that call returns, or startup recovery will handle process loss.
				# Do not mark it orphaned while it is still running.
				self._active = {run_id: managed for run_id, managed in self._active.items()
					if managed.task in pending}
				return
		self._active.clear()

	async def drain(self) -> None:
		"""Lifecycle barrier: final diagnostics must precede telemetry writer shutdown.

		A grace timeout is not completion of an owned SQL/SDK operation. Do not cancel
		its finalization again or close its resources while waiting for the real exit.
		"""
		from app.documents.io_tasks import drain_task
		tasks = tuple(managed.task for managed in self._active.values() if managed.task is not None)
		if tasks:
			async def wait():
				await asyncio.gather(*tasks, return_exceptions=True)
			await drain_task(asyncio.create_task(wait()))


generation_task_manager = GenerationTaskManager()



def _event(event_type: str, **payload) -> bytes:
	return (json.dumps({"type": event_type, **payload}, ensure_ascii=False) + "\n").encode("utf-8")
