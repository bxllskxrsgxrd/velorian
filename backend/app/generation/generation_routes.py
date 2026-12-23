import asyncio
import hashlib
import logging
import re
import time
from contextlib import ExitStack
from collections.abc import AsyncIterator
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import StreamingResponse
from groq import APIConnectionError, APIStatusError, APITimeoutError
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload
from sqlalchemy.exc import DBAPIError

from app.providers import chat_providers
from app.providers.paid_calls import completion as paid_completion
from app.providers.ai_usage import AIInteractionStatus, AITaskType, _log_ai_usage_async as _log_ai_usage, ai_usage_logger
from app.auth.auth import get_current_user
from app.chat.branch_summaries import _update_branch_summary
from app.chat.chat_attachments import FILE_REQUEST_PATTERN, copy_message_attachments, pending_message_attachments, prepare_message_attachments, prepare_project_attachments, store_message_attachments
from app.chat.chat_branches import _active_branch_messages, _message_parent_ids, select_branch_variant
from app.chat.chat_context import build_chat_context
from app.chat.memory import retrieve_relevant_memory_async
from app.providers.chat_providers import _chat_providers, _safe_ai_error
from app.core.config import settings
from app.chat.conversations import clean_title as _clean_title, message_payload as _message_payload, owned_conversation as _owned_conversation
from app.core.database import get_db
from app.core.errors import AppError
from app.generation.generation_runs import (
	interrupt_orphaned_generation_runs,
	get_generation_run,
	get_generation_run_by_assistant_message,
	get_generation_run_by_idempotency_key,
	get_or_create_generation_run,
	list_active_generation_runs,
)
from app.generation.generation_tasks import GENERATION_EVENT_QUEUE_SIZE, GenerationEvent, _event, generation_task_manager
from app.generation.generation_worker import ChatGenerationSpec, _execute_chat_generation, _finalize_generation_in_thread, _run_generation_db
from app.core.models import Conversation, GenerationRun, GenerationRunStatus, Message, User, utc_now
from app.core.observability import defer_activity_event, log_technical_event, safe_db_driver_code
from app.core.diagnostic_context import bind_entities, capture_context, contextualize_stream
from app.knowledge.rag import estimate_tokens
from app.core.rate_limit import rate_limiter
from app.projects import locking
from app.generation import diagnostic_timing
from app.projects.service import owned_project


router = APIRouter(prefix=settings.api_prefix, tags=["chat"])
logger = logging.getLogger("velorian")


def _request_id(request: Request) -> str:
	return getattr(request.state, "request_id", str(uuid4()))


def _bind_generation_diagnostics(request: Request | None, run: GenerationRun, project_id: str | None = None) -> None:
	context = generation_task_manager.bind_diagnostic_context(run.id, run.user_id, run.conversation_id, project_id, persisted_run=run)
	if request is not None:
		request.state.diagnostic_context = context


TITLE_PROMPT = """Create a short sidebar-style title for the user's first message.

Name the underlying problem, function, or communicative intent—not the wording of the request. After identifying it, remove causes, circumstances, symptoms, and consequences whenever the title remains unambiguous. Prefer a short problem or function category to a detailed description of the specific case.

Do not invent a technical cause or failure mechanism unless the user explicitly established it. Do not merely quote, retell, or briefly paraphrase the message.

For greetings, thanks, confirmations, and other conversational messages, use an abstract intent label rather than echoing the message. Semantically equivalent concise titles are acceptable; do not force a specific wording.

Examples:
"хай мэн" -> "Приветствие"
"спасибо" -> "Благодарность"
"что умеешь?" -> "Возможности ассистента"
"при редактировании сообщения новая ветка почему-то получает сообщения из соседней ветки" -> "Утечка контекста между ветками"
"после перехода на /chat/123 напрямую вместо диалога открывается пустая страница" -> "Пустая страница при открытии чата"
"когда открываю новый чат, курсор не появляется в textarea и сначала приходится кликать мышкой" -> "Автофокус нового чата"

Use the user's language. Return only the title."""
TITLE_PROMPT_VERSION = "title:v4"
TITLE_INPUT_LIMIT = 12_000
GENERIC_CHAT_TITLES = {
	"new chat",
	"question",
	"user question",
	"help with a problem",
	"need to fix",
	"новый чат",
	"вопрос",
	"вопрос пользователя",
	"помощь с проблемой",
}


def _normalize_generated_title(source: str) -> str | None:
	title = re.sub(r"\s+", " ", source).strip()
	if not title:
		return None
	title = re.sub(r"^#{1,6}\s*", "", title).strip()
	for wrapper in ("**", "__", "`", "*", "_"):
		if title.startswith(wrapper) and title.endswith(wrapper) and len(title) > len(wrapper) * 2:
			title = title[len(wrapper):-len(wrapper)].strip()
			break
	for opening, closing in (("\"", "\""), ("'", "'"), ("«", "»"), ("“", "”"), ("„", "”"), ("‟", "”")):
		if title.startswith(opening) and title.endswith(closing) and len(title) > 2:
			title = title[1:-1].strip()
			break
	title = re.sub(r"^(?:chat\s+title|title|название|заголовок)\s*:\s*", "", title, flags=re.IGNORECASE)
	title = re.sub(r"[\"«»“”„‟]", "", title)
	title = re.sub(r"\s+", " ", title).strip(" .!?")
	if title.casefold() in GENERIC_CHAT_TITLES:
		return None
	if len(title) > 160:
		return None
	return title


def _title_input(first_message: str) -> str:
	if len(first_message) <= TITLE_INPUT_LIMIT:
		return first_message
	half = TITLE_INPUT_LIMIT // 2
	return f"{first_message[:half]}\n…\n{first_message[-half:]}"


def _title_messages(first_message: str) -> list[dict[str, str]]:
	return [
		{"role": "system", "content": TITLE_PROMPT},
		{"role": "user", "content": _title_input(first_message)},
	]


async def _generate_chat_title(
	first_message: str,
	fallback_source: str,
	*,
	user_id: str | None = None,
	conversation_id: str | None = None,
	correlation_id: str | None = None,
) -> str:
	if chat_providers.client is None or not first_message.strip():
		return _clean_title(fallback_source)
	try:
		task_type: AITaskType = "title"
		reasoning_effort: str | None = None
		completion_options = {
			"model": settings.groq_model,
			"messages": _title_messages(first_message),
			"stream": False,
			"max_completion_tokens": 128,
			"temperature": 0.2,
		}
		if settings.groq_model.startswith("openai/gpt-oss-"):
			reasoning_effort = "low"
			completion_options.update(reasoning_effort=reasoning_effort, include_reasoning=False)
		started = time.perf_counter()
		usage_event_id = str(uuid4())
		completion = None
		status: AIInteractionStatus = "error"
		try:
			completion = await paid_completion(chat_providers.client.chat.completions.create, completion_options,
				user_id=user_id, correlation_id=correlation_id, purpose="title", event_id=usage_event_id)
			status = "success"
		except asyncio.CancelledError:
			status = "cancelled"
			raise
		except (APIStatusError, APIConnectionError, APITimeoutError) as error:
			log_groq_api_error(
				logger,
				error,
				purpose="title",
				task_type=task_type,
				provider="groq",
				model=settings.groq_model,
				latency_ms=(time.perf_counter() - started) * 1000,
				request_options=completion_options,
			)
			raise
		finally:
			await _log_ai_usage(
				completion,
				purpose="title",
				task_type=task_type,
				provider="groq",
				model=settings.groq_model,
				prompt_version=TITLE_PROMPT_VERSION,
				reasoning_effort=reasoning_effort,
				status=status,
				latency_ms=(time.perf_counter() - started) * 1000,
				event_id=usage_event_id,
				user_id=user_id,
				conversation_id=conversation_id,
				correlation_id=correlation_id,
				defer_persistence=True,
			)
		content = completion.choices[0].message.content if completion.choices else ""
		ai_usage_logger.info("Semantic chat title raw=%r", content)
		title = _normalize_generated_title(content) if isinstance(content, str) else None
		if title:
			return title
		logger.warning("Semantic chat title generation returned unusable content; using fallback")
	except Exception as error:
		logger.warning("Semantic chat title generation failed; using fallback: error_type=%s", type(error).__name__)
	return _clean_title(fallback_source)


def _generation_idempotency_key(request_id: str) -> str:
	value = f"chat:{request_id}"
	if len(value) <= 128:
		return value
	return f"chat:{hashlib.sha256(request_id.encode('utf-8')).hexdigest()}"


def _generation_streaming_response(
	*,
	run_id: str,
	queue: asyncio.Queue[GenerationEvent],
	meta_event: bytes,
	subscription_type: str = "initial",
	correlation_id: str | None = None,
) -> StreamingResponse:
	async def events() -> AsyncIterator[bytes]:
		close_reason = "unknown"
		terminal_kind: str | None = None
		log_technical_event("info", "GENERATION_SUBSCRIPTION_OPENED", run_id=run_id,
			correlation_id=correlation_id, subscription_type=subscription_type)
		try:
			if meta_event.startswith(b'{"type": "snapshot"'):
				log_technical_event("info", "GENERATION_SNAPSHOT_SENT", run_id=run_id,
					correlation_id=correlation_id, subscription_type=subscription_type)
			yield meta_event
			while True:
				event = await queue.get()
				if event is None:
					close_reason = f"terminal_{terminal_kind}" if terminal_kind else "task_ended"
					break
				if event.startswith(b'{"type": "done"'):
					terminal_kind = "done"
				elif event.startswith(b'{"type": "error"'):
					terminal_kind = "error"
					terminal_payload = generation_task_manager._event_payload(event) or {}
					log_technical_event("warning", "GENERATION_SUBSCRIPTION_TERMINAL_ERROR", run_id=run_id,
						correlation_id=correlation_id, subscription_type=subscription_type,
						error_code=terminal_payload.get("code"),
						sequence=terminal_payload.get("sequence"))
				yield event
		except (asyncio.CancelledError, GeneratorExit):
			close_reason = "connection_closed"
			raise
		finally:
			generation_task_manager.unsubscribe(run_id, queue)
			log_technical_event("info", "GENERATION_SUBSCRIPTION_CLOSED", run_id=run_id,
				correlation_id=correlation_id, subscription_type=subscription_type, close_reason=close_reason)

	return StreamingResponse(
		contextualize_stream(events(), capture_context()),
		media_type="application/x-ndjson",
		headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
	)


def _existing_generation_response(
	*,
	run: GenerationRun,
	conversation: Conversation,
	db: Session,
) -> StreamingResponse:
	user_message = db.scalar(
		select(Message)
		.options(selectinload(Message.attachments), selectinload(Message.ratings))
		.where(Message.id == run.branch_anchor_message_id)
	)
	assistant_message = db.scalar(
		select(Message)
		.options(selectinload(Message.attachments), selectinload(Message.ratings))
		.where(Message.id == run.assistant_message_id)
	) if run.assistant_message_id else None
	if user_message is None or assistant_message is None:
		raise AppError(409, "GENERATION_STATE_INVALID", "Состояние генерации повреждено")
	meta = _event(
		"meta",
		conversationId=conversation.id,
		conversationTitle=conversation.title,
		userMessage=_message_payload(user_message),
		assistantMessageId=assistant_message.id,
		generationRunId=run.id,
		requestId=run.correlation_id,
	)
	if generation_task_manager.has_task(run.id):
		queue = generation_task_manager.subscribe(run.id)
		return _generation_streaming_response(run_id=run.id, queue=queue, meta_event=meta,
			correlation_id=run.correlation_id)
	queue: asyncio.Queue[GenerationEvent] = asyncio.Queue(maxsize=GENERATION_EVENT_QUEUE_SIZE)
	if run.status == GenerationRunStatus.COMPLETED and assistant_message.status == "done":
		queue.put_nowait(_event("done", messageId=assistant_message.id, message=_message_payload(assistant_message)))
	else:
		code = assistant_message.error_code or (
			"GENERATION_STOPPED" if run.status == GenerationRunStatus.STOPPED else "GENERATION_INTERRUPTED"
		)
		message = assistant_message.content or "Генерация не была завершена"
		queue.put_nowait(_event("error", code=code, message=message, requestId=run.correlation_id))
	queue.put_nowait(None)
	return _generation_streaming_response(run_id=run.id, queue=queue, meta_event=meta,
		correlation_id=run.correlation_id)


def _generation_scope(
	db: Session,
	*,
	user_id: str,
	conversation_id: str,
	run_id: str,
	assistant_message_id: str | None = None,
) -> tuple[GenerationRun, Message]:
	run = db.scalar(select(GenerationRun).where(
		GenerationRun.id == run_id,
		GenerationRun.user_id == user_id,
		GenerationRun.conversation_id == conversation_id,
	))
	if run is None or run.assistant_message_id is None:
		raise AppError(404, "GENERATION_NOT_FOUND", "Генерация не найдена")
	if assistant_message_id is not None and run.assistant_message_id != assistant_message_id:
		raise AppError(404, "GENERATION_NOT_FOUND", "Генерация не найдена")
	messages = list(db.scalars(
		select(Message)
		.where(Message.conversation_id == conversation_id)
		.order_by(Message.created_at, Message.id)
	))
	active_ids = {message.id for message in _active_branch_messages(messages)}
	if run.branch_anchor_message_id not in active_ids or run.assistant_message_id not in active_ids:
		raise AppError(409, "GENERATION_BRANCH_INACTIVE", "Генерация относится к другой ветке диалога")
	assistant_message = next((message for message in messages if message.id == run.assistant_message_id), None)
	if assistant_message is None:
		raise AppError(404, "GENERATION_NOT_FOUND", "Сообщение генерации не найдено")
	return run, assistant_message


def _generation_state_payload(run: GenerationRun, assistant_message: Message) -> dict[str, object]:
	managed = generation_task_manager.snapshot(run.id)
	status = str(managed["status"]) if managed is not None else run.status.value
	content = str(managed["content"]) if managed is not None else assistant_message.content
	sequence = int(managed["sequence"]) if managed is not None else 0
	message = _message_payload(assistant_message)
	message["content"] = content
	if status in {GenerationRunStatus.QUEUED.value, GenerationRunStatus.RUNNING.value}:
		message["status"] = "streaming"
	return {
		"runId": run.id,
		"conversationId": run.conversation_id,
		"branchAnchorMessageId": run.branch_anchor_message_id,
		"assistantMessageId": assistant_message.id,
		"status": status,
		"content": content,
		"sequence": sequence,
		"errorCode": run.error_code,
		"requestId": run.correlation_id,
		"message": message,
	}


@router.get("/conversations/{conversation_id}/generation")
def get_conversation_generation(
	conversation_id: str,
	user: User = Depends(get_current_user),
	db: Session = Depends(get_db),
):
	_owned_conversation(db, conversation_id, user.id)
	messages = list(db.scalars(
		select(Message)
		.where(Message.conversation_id == conversation_id)
		.order_by(Message.created_at, Message.id)
	))
	latest_user = next((message for message in reversed(_active_branch_messages(messages)) if message.role == "user"), None)
	if latest_user is None:
		return {"generation": None}
	run = db.scalar(
		select(GenerationRun)
		.where(
			GenerationRun.user_id == user.id,
			GenerationRun.conversation_id == conversation_id,
			GenerationRun.branch_anchor_message_id == latest_user.id,
		)
		.order_by(GenerationRun.created_at.desc(), GenerationRun.id.desc())
	)
	if run is None or run.assistant_message_id is None:
		return {"generation": None}
	assistant_message = next((message for message in messages if message.id == run.assistant_message_id), None)
	if assistant_message is None:
		return {"generation": None}
	return {"generation": _generation_state_payload(run, assistant_message)}


@router.get("/generation-runs/{run_id}")
def get_generation_state(
	run_id: str,
	conversation_id: str,
	assistant_message_id: str | None = None,
	user: User = Depends(get_current_user),
	db: Session = Depends(get_db),
):
	run, assistant_message = _generation_scope(
		db,
		user_id=user.id,
		conversation_id=conversation_id,
		run_id=run_id,
		assistant_message_id=assistant_message_id,
	)
	return {"generation": _generation_state_payload(run, assistant_message)}


@router.get("/generation-runs/{run_id}/stream")
async def reconnect_generation_stream(
	run_id: str,
	conversation_id: str,
	assistant_message_id: str,
	user: User = Depends(get_current_user),
	db: Session = Depends(get_db),
	request: Request = None,
):
	try:
		run, assistant_message = _generation_scope(db, user_id=user.id, conversation_id=conversation_id,
			run_id=run_id, assistant_message_id=assistant_message_id)
		user_id, key = user.id, run.idempotency_key
		# POST holds this gate through registration. End the read transaction
		# before waiting, and re-read after creation/registration has settled.
		db.rollback()
		async with generation_task_manager.serialize_request(user_id, key):
			run, assistant_message = _generation_scope(db, user_id=user_id, conversation_id=conversation_id,
				run_id=run_id, assistant_message_id=assistant_message_id)
			_bind_generation_diagnostics(request, run)
			if run.status in {GenerationRunStatus.QUEUED, GenerationRunStatus.RUNNING} and generation_task_manager.has_task(run.id):
				queue, snapshot_event = generation_task_manager.subscribe_with_snapshot(run.id)
				return _generation_streaming_response(run_id=run.id, queue=queue,
					meta_event=snapshot_event, subscription_type="reconnect",
					correlation_id=run.correlation_id)
			state = _generation_state_payload(run, assistant_message)
			if run.status not in {GenerationRunStatus.QUEUED, GenerationRunStatus.RUNNING}:
				state.update(status=run.status.value, content=assistant_message.content, message=_message_payload(assistant_message))
	except DBAPIError as error:
		db.rollback()
		log_technical_event("error", "GENERATION_RECONNECT_FAILED", run_id=run_id,
			error_stage="state_recovery", exception_type=type(error).__name__,
			db_driver_code=safe_db_driver_code(error), subscription_type="reconnect")
		raise AppError(503, "AI_SERVICE_ERROR", "Не удалось проверить состояние генерации. Повторите подключение позже.") from None
	snapshot_event = _event(
		"snapshot",
		generationRunId=run.id,
		assistantMessageId=assistant_message.id,
		sequence=state["sequence"],
		status=state["status"],
		content=state["content"],
		errorCode=state["errorCode"],
		requestId=state["requestId"],
		message=state["message"],
	)

	async def terminal_snapshot() -> AsyncIterator[bytes]:
		log_technical_event("info", "GENERATION_SUBSCRIPTION_OPENED", run_id=run_id,
			correlation_id=run.correlation_id, subscription_type="reconnect")
		close_reason = "unknown"
		try:
			log_technical_event("info", "GENERATION_SNAPSHOT_SENT", run_id=run_id,
				correlation_id=run.correlation_id, subscription_type="reconnect",
				sequence=state["sequence"], status=state["status"])
			yield snapshot_event
			if state["status"] in {"queued", "running"}:
				log_technical_event("warning", "GENERATION_TASK_MISSING", run_id=run_id,
					correlation_id=run.correlation_id, error_stage="state_recovery",
					partial_chars=len(str(state["content"] or "")), sequence=state["sequence"])
				log_technical_event("warning", "GENERATION_SUBSCRIPTION_TERMINAL_ERROR", run_id=run_id,
					correlation_id=run.correlation_id, error_code="AI_ERROR", sequence=state["sequence"])
				yield _event("error", code="AI_ERROR",
					message="Задача генерации недоступна. Завершение сохранённого ответа не подтверждено.",
					requestId=state["requestId"], generationRunId=run_id, sequence=state["sequence"])
				close_reason = "terminal_error"
			else:
				close_reason = "terminal_snapshot"
		except (asyncio.CancelledError, GeneratorExit):
			close_reason = "connection_closed"
			raise
		finally:
			log_technical_event("info", "GENERATION_SUBSCRIPTION_CLOSED", run_id=run_id,
				correlation_id=run.correlation_id, subscription_type="reconnect", close_reason=close_reason)
	return StreamingResponse(
		contextualize_stream(terminal_snapshot(), capture_context()),
		media_type="application/x-ndjson",
		headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
	)


@router.post("/conversations/{conversation_id}/stream")
async def stream_chat(
	request: Request,
	conversation_id: str,
	prompt: str = Form(default=""),
	web_search: bool = Form(default=False),
	search_mode: Literal["none", "web", "knowledge"] = Form(default="none"),
	model_id: str = Form(default=""),
	retry_message_id: str | None = Form(default=None),
	edit_message_id: str | None = Form(default=None),
	files: list[UploadFile] = File(default=[]),
	user: User = Depends(get_current_user),
	db: Session = Depends(get_db),
):
	user_id = user.id
	key = _generation_idempotency_key(_request_id(request))
	db.rollback()
	async with generation_task_manager.serialize_conversation(user_id, conversation_id):
		async with generation_task_manager.serialize_request(user_id, key):
			conversation = _owned_conversation(db, conversation_id, user_id)
			project_id = conversation.project_id
			request.state.diagnostic_context = bind_entities(user_id=user_id, conversation_id=conversation.id, project_id=project_id)
			with ExitStack() as preparation:
				async with locking.project_transaction(db, user_id, project_id):
					existing = get_generation_run_by_idempotency_key(user_id=user_id, idempotency_key=key)
					if project_id is not None and existing is None:
						owned_project(db, project_id, user_id, active=True)
					db.refresh(user)
					db.expunge_all()
					db.rollback()
					preparation.enter_context(generation_task_manager.preparing_conversation(user_id, conversation_id))
					if existing is None:
						request.state.generation_admission = preparation.enter_context(generation_task_manager.admit(user_id))
				try:
					return await _start_chat(
						request, conversation_id, prompt, web_search, search_mode, model_id,
						retry_message_id, edit_message_id, files, user, db,
					)
				finally:
					# Roll back an interrupted startup before clearing its admission.
					db.rollback()


async def _start_chat(
	request: Request,
	conversation_id: str,
	prompt: str,
	web_search: bool,
	search_mode: Literal["none", "web", "knowledge"],
	model_id: str,
	retry_message_id: str | None,
	edit_message_id: str | None,
	files: list[UploadFile],
	user: User,
	db: Session,
):
	rate_limiter.check(f"chat:{user.id}")
	conversation = _owned_conversation(db, conversation_id, user.id)
	chat_model = _chat_providers().resolve_model(model_id)
	request_id = _request_id(request)
	idempotency_key = _generation_idempotency_key(request_id)
	existing_run = get_generation_run_by_idempotency_key(
		user_id=user.id,
		idempotency_key=idempotency_key,
	)
	if existing_run is not None:
		if existing_run.conversation_id != conversation.id:
			raise AppError(409, "GENERATION_IDEMPOTENCY_CONFLICT", "Идентификатор запроса уже используется")
		_bind_generation_diagnostics(request, existing_run, conversation.project_id)
		return _existing_generation_response(run=existing_run, conversation=conversation, db=db)
	if web_search and search_mode == "none":
		search_mode = "web"
	web_search = search_mode == "web"

	prompt = prompt.strip()
	title_source = prompt
	prompt, automatic_paste = prepare_message_attachments(prompt, files, retry_message_id=retry_message_id)
	if retry_message_id and edit_message_id:
		raise AppError(422, "INVALID_MESSAGE_ACTION", "Нельзя одновременно повторить и изменить сообщение")
	branch_history = list(db.scalars(
		select(Message)
		.where(Message.conversation_id == conversation.id)
		.order_by(Message.created_at, Message.id)
	))
	parent_ids = _message_parent_ids(branch_history)
	active_branch = _active_branch_messages(branch_history)
	active_branch_ids = {message.id for message in active_branch}
	if not edit_message_id:
		candidates = list_active_generation_runs(user_id=user.id, conversation_id=conversation.id)
		owner_id, chat_id = user.id, conversation.id
		for candidate in candidates:
			if candidate.branch_anchor_message_id not in active_branch_ids:
				continue
			db.rollback()
			# The conversation gate excludes other starters. The old request gate
			# additionally rules out an in-flight creation/registration of this run.
			async with generation_task_manager.serialize_request(owner_id, candidate.idempotency_key):
				try:
					current = get_generation_run_by_idempotency_key(user_id=owner_id, idempotency_key=candidate.idempotency_key)
					if current is None or current.conversation_id != chat_id:
						raise AppError(503, "AI_SERVICE_ERROR", "Не удалось подтвердить состояние генерации")
					if current.status not in {GenerationRunStatus.QUEUED, GenerationRunStatus.RUNNING}:
						continue
					if generation_task_manager.has_task(current.id):
						raise AppError(409, "GENERATION_ALREADY_ACTIVE", "В этой ветке уже выполняется генерация")
					current_run_id = current.id
					await _run_generation_db(lambda: interrupt_orphaned_generation_runs(
						user_id=owner_id, conversation_id=chat_id, run_id=current_run_id))
					confirmed = get_generation_run_by_idempotency_key(user_id=owner_id, idempotency_key=current.idempotency_key)
					if confirmed is None or confirmed.status in {GenerationRunStatus.QUEUED, GenerationRunStatus.RUNNING}:
						raise AppError(503, "AI_SERVICE_ERROR", "Не удалось сохранить восстановление генерации")
					log_technical_event("warning", "GENERATION_ORPHAN_RECOVERED", run_id=current.id,
						correlation_id=current.correlation_id, provider=current.provider,
						model=current.model, status=confirmed.status.value, error_stage="state_recovery")
				except DBAPIError as error:
					log_technical_event("error", "GENERATION_ORPHAN_RECOVERY_FAILED", run_id=candidate.id,
						correlation_id=candidate.correlation_id, provider=candidate.provider,
						model=candidate.model, error_stage="state_recovery",
						exception_type=type(error).__name__, db_driver_code=safe_db_driver_code(error))
					raise AppError(503, "AI_SERVICE_ERROR", "Не удалось сохранить восстановление генерации") from None
		# Discard the pre-recovery ORM snapshot before preparing the next messages.
		db.expire_all()
	active_parent_id = next(
		(message.id for message in reversed(active_branch) if message.role == "assistant"),
		None,
	)
	prepared_attachments = None
	prepared_title = None
	budgeted = settings.is_production or settings.ai_user_daily_budget_usd is not None
	db.refresh(conversation)
	db.expunge_all()
	db.rollback()
	if not retry_message_id and not edit_message_id:
		if not prompt and not files and automatic_paste is None:
			raise AppError(422, "EMPTY_MESSAGE", "Введите сообщение или прикрепите файл")
		if estimate_tokens(prompt) > settings.max_input_tokens // 2:
			raise AppError(413, "MESSAGE_TOO_LARGE", "Сообщение слишком большое")
		prepared_attachments = await prepare_project_attachments(user.id, conversation.id, files, automatic_paste,
			client=chat_providers.client, request_id=request_id)
		if conversation.title == "Новый чат" and not any(message.role == "user" for message in branch_history):
			prepared_title = await _generate_chat_title(title_source, title_source or prompt or files[0].filename or "Новый чат",
				user_id=user.id, conversation_id=conversation.id, correlation_id=request_id)
	db.add(conversation)
	async with pending_message_attachments(db) as pending_files:
		if edit_message_id:
			if not prompt and automatic_paste is None:
				raise AppError(422, "EMPTY_MESSAGE", "Введите изменённый текст сообщения")
			source_user_message = db.scalar(
				select(Message).options(selectinload(Message.attachments)).where(
					Message.id == edit_message_id,
					Message.conversation_id == conversation.id,
					Message.role == "user",
				)
			)
			if source_user_message is None:
				raise AppError(404, "MESSAGE_NOT_FOUND", "Сообщение для редактирования не найдено")
			branch_group_id = source_user_message.branch_group_id or source_user_message.id
			select_branch_variant(db, conversation.id, branch_group_id, None)
			user_message = Message(
				conversation_id=conversation.id,
				role="user",
				content=prompt,
				status="done",
				branch_group_id=branch_group_id,
				reply_to_id=parent_ids.get(source_user_message.id),
				is_active=True,
				search_mode=search_mode,
				model_id=chat_model.id,
			)
			db.add(user_message)
			db.flush()
			await copy_message_attachments(db, user.id, source_user_message, user_message, pending_files=pending_files)
		elif retry_message_id:
			source_user_message = db.scalar(
				select(Message).options(selectinload(Message.attachments)).where(
					Message.id == retry_message_id,
					Message.conversation_id == conversation.id,
					Message.role == "user",
				)
			)
			if source_user_message is None:
				raise AppError(404, "MESSAGE_NOT_FOUND", "Сообщение для повтора не найдено")
			prompt = source_user_message.content
			if source_user_message.search_mode != "none":
				search_mode = source_user_message.search_mode
				web_search = search_mode == "web"
			user_message = Message(
				conversation_id=conversation.id,
				role="user",
				content=prompt,
				status="done",
				reply_to_id=active_parent_id,
				search_mode=search_mode,
				model_id=chat_model.id,
			)
			db.add(user_message)
			db.flush()
			user_message.branch_group_id = user_message.id
			await copy_message_attachments(db, user.id, source_user_message, user_message, pending_files=pending_files)
		else:
			if not prompt and not files and automatic_paste is None:
				raise AppError(422, "EMPTY_MESSAGE", "Введите сообщение или прикрепите файл")
			if estimate_tokens(prompt) > settings.max_input_tokens // 2:
				raise AppError(413, "MESSAGE_TOO_LARGE", "Сообщение слишком большое")
			user_message = Message(
				conversation_id=conversation.id,
				role="user",
				content=prompt,
				status="done",
				reply_to_id=active_parent_id,
				search_mode=search_mode,
				model_id=chat_model.id,
			)
			db.add(user_message)
			db.flush()
			user_message.branch_group_id = user_message.id

			await store_message_attachments(
				db, user.id, user_message, files, automatic_paste, client=chat_providers.client, request_id=request_id, pending_files=pending_files,
				**({"prepared_attachments": prepared_attachments} if prepared_attachments is not None else {}),
			)

			if conversation.title == "Новый чат" and not any(message.role == "user" for message in branch_history):
				fallback_source = title_source or prompt or files[0].filename or "Новый чат"
				conversation.title = prepared_title if prepared_title is not None else await _generate_chat_title(
					title_source,
					fallback_source,
					user_id=user.id,
					conversation_id=conversation.id,
					correlation_id=request_id,
				)
			conversation.updated_at = utc_now()

		assistant_message = Message(
			conversation_id=conversation.id,
			role="assistant",
			content="",
			status="streaming",
			reply_to_id=user_message.id,
			model_id=chat_model.id,
		)
		db.add(assistant_message)
		conversation.updated_at = utc_now()
		db.flush()
		assistant_id = assistant_message.id
		generation_run, _created = get_or_create_generation_run(
			user_id=user.id,
			conversation_id=conversation.id,
			branch_anchor_message_id=user_message.id,
			assistant_message_id=assistant_id,
			idempotency_key=idempotency_key,
			provider=chat_model.provider,
			model=chat_model.provider_model,
			correlation_id=request_id,
			db=db,
		)
		db.commit()
	_bind_generation_diagnostics(request, generation_run, conversation.project_id)
	if _created:
		diagnostic_timing.changed(generation_run,created=True)
		defer_activity_event(user_id=user.id,
			event_type='message.edited' if edit_message_id else 'message.retried' if retry_message_id else 'message.sent',
			resource_type='message',resource_id=user_message.id,conversation_id=conversation.id,
			project_id=conversation.project_id,generation_run_id=generation_run.id,correlation_id=request_id)
	if not retry_message_id and not edit_message_id and (files or automatic_paste is not None):
		defer_activity_event(
			user_id=user.id,
			event_type="file.uploaded",
			resource_type="conversation",
			resource_id=conversation.id,
			correlation_id=request_id,
		)
	user_message = db.scalar(
		select(Message).options(selectinload(Message.attachments), selectinload(Message.ratings))
		.where(Message.id == user_message.id)
	)
	try:
		user_payload = _message_payload(user_message)
		file_generation = bool(FILE_REQUEST_PATTERN.search(prompt))
		ai_messages, knowledge_result, uses_knowledge_context, excluded_history = build_chat_context(
			db,
			conversation.id,
			user.id,
			prompt,
			user_message,
			knowledge_search=search_mode == "knowledge",
			file_generation=file_generation,
			retrieved_memory=await retrieve_relevant_memory_async(user.id, prompt, conversation_id=conversation.id),
		)
		summary_updated = await _update_branch_summary(
			chat_providers.client,
			db,
			conversation.id,
			user_message,
			excluded_history,
			correlation_id=request_id,
			user_id=user.id,
			**({"release_transaction": True} if conversation.project_id is not None or budgeted else {}),
		)
		if summary_updated:
			ai_messages, knowledge_result, uses_knowledge_context, excluded_history = build_chat_context(
				db,
				conversation.id,
				user.id,
				prompt,
				user_message,
				knowledge_search=search_mode == "knowledge",
				file_generation=file_generation,
				retrieved_memory=await retrieve_relevant_memory_async(user.id, prompt, conversation_id=conversation.id),
			)
		if excluded_history:
			logger.warning(
				"Chat blocked because evicted branch history is not covered by a saved summary: conversation_id=%s uncovered_messages=%s",
				conversation.id,
				len(excluded_history),
			)
			raise AppError(
				503,
				"BRANCH_SUMMARY_UNAVAILABLE",
				"Не удалось безопасно восстановить контекст диалога. Повторите запрос позже.",
				{"uncoveredMessages": len(excluded_history)},
			)
		if knowledge_result is not None:
			assistant_message.knowledge_sources = [
				{
					"id": item.id, "title": item.title, "sourceType": item.source_type, "rating": item.rating,
					"approach": {"id": item.approach.id, "name": item.approach.name, "slug": item.approach.slug} if item.approach else None,
				}
				for item in knowledge_result.items
			]
			db.commit()
		if file_generation:
			task_type: AITaskType = "file_generation"
			prompt_version = "file_generation:v1"
		elif web_search or uses_knowledge_context:
			task_type = "knowledge"
			prompt_version = "knowledge:v1"
		else:
			task_type = "chat"
			prompt_version = "chat:v1"
	except asyncio.CancelledError:
		db.rollback()
		failed_assistant = db.get(Message, assistant_id)
		await _finalize_generation_in_thread(
			user_id=user.id,
			run_id=generation_run.id,
			status=GenerationRunStatus.INTERRUPTED,
			assistant_content=failed_assistant.content if failed_assistant is not None else "",
			request_id=request_id,
		)
		raise
	except AppError as error:
		db.rollback()
		await _finalize_generation_in_thread(
			user_id=user.id,
			run_id=generation_run.id,
			status=GenerationRunStatus.FAILED,
			assistant_content=error.message,
			error_code=error.code,
			request_id=request_id,
		)
		raise
	except Exception as error:
		db.rollback()
		code, message = _safe_ai_error(error)
		await _finalize_generation_in_thread(
			user_id=user.id,
			run_id=generation_run.id,
			status=GenerationRunStatus.FAILED,
			assistant_content=message,
			error_code=code,
			request_id=request_id,
		)
		raise

	spec = ChatGenerationSpec(
		run_id=generation_run.id,
		user_id=user.id,
		conversation_id=conversation.id,
		user_message_id=user_message.id,
		user_message_content=user_message.content,
		assistant_message_id=assistant_id,
		prompt=prompt,
		request_id=request_id,
		ai_messages=ai_messages,
		web_search=web_search,
		model=chat_model,
		task_type=task_type,
		prompt_version=prompt_version,
		diagnostic_context=capture_context(),
	)
	db.expunge_all()
	db.rollback()
	queue = generation_task_manager.start(
		generation_run.id,
		lambda publish, cancel_status: _execute_chat_generation(spec, publish, cancel_status),
		assistant_message_id=assistant_id,
		request_id=request_id,
		admission=getattr(request.state, "generation_admission", None),
	)
	meta = _event(
		"meta",
		conversationId=conversation.id,
		conversationTitle=conversation.title,
		userMessage=user_payload,
		assistantMessageId=assistant_id,
		generationRunId=generation_run.id,
		requestId=request_id,
	)
	return _generation_streaming_response(run_id=generation_run.id, queue=queue, meta_event=meta,
		correlation_id=request_id)


@router.post("/messages/{message_id}/stop-generation")
async def stop_message_generation(
	message_id: str,
	user: User = Depends(get_current_user),
	db: Session = Depends(get_db),
	request: Request = None,
):
	run = get_generation_run_by_assistant_message(user_id=user.id, assistant_message_id=message_id)
	if run is None:
		raise AppError(404, "GENERATION_NOT_FOUND", "Активная генерация не найдена")
	_bind_generation_diagnostics(request, run)
	user_id, conversation_id = user.id, run.conversation_id
	db.rollback()
	async with generation_task_manager.serialize_conversation(user_id, conversation_id):
		return await _stop_message_generation(message_id, user, db)


async def _stop_message_generation(message_id: str, user: User, db: Session):
	run = get_generation_run_by_assistant_message(user_id=user.id, assistant_message_id=message_id)
	if run is None:
		raise AppError(404, "GENERATION_NOT_FOUND", "Активная генерация не найдена")
	if run.status in {
		GenerationRunStatus.COMPLETED,
		GenerationRunStatus.FAILED,
		GenerationRunStatus.STOPPED,
		GenerationRunStatus.INTERRUPTED,
	}:
		return {"generation": {"id": run.id, "status": run.status.value, "messageId": message_id}}

	managed_snapshot = generation_task_manager.snapshot(run.id)
	await generation_task_manager.cancel(run.id, GenerationRunStatus.STOPPED)
	assistant_message = db.get(Message, message_id)
	managed_content = managed_snapshot.get("content") if managed_snapshot is not None else None
	final_run, changed = await _finalize_generation_in_thread(
		user_id=user.id,
		run_id=run.id,
		status=GenerationRunStatus.STOPPED,
		assistant_content=(
			managed_content
			if isinstance(managed_content, str)
			else assistant_message.content if assistant_message is not None else ""
		),
		request_id=run.correlation_id,
	)
	if changed:
		log_technical_event(
			"info",
			"GENERATION_STOPPED",
			correlation_id=run.correlation_id,
			run_id=run.id,
			provider=run.provider,
			model=run.model,
			status=final_run.status.value,
		)
	final_user_id, final_run_id = user.id, run.id
	final_status = await _run_generation_db(
		lambda: get_generation_run(user_id=final_user_id, run_id=final_run_id).status)
	if final_status == GenerationRunStatus.STOPPED:
		defer_activity_event(user_id=final_user_id,event_type='generation.stopped',resource_type='message',
			resource_id=message_id,conversation_id=run.conversation_id,generation_run_id=final_run_id)
	return {"generation": {"id": final_run_id, "status": final_status.value, "messageId": message_id}}
