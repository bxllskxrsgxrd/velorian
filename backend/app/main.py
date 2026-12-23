import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.providers import chat_providers
from app.admin.admin_users import router as admin_users_router
from app.admin.analytics import router as admin_analytics_router
from app.admin.generation_timeline import router as generation_timeline_router
from app.admin.observability import router as admin_observability_router
from app.admin.diagnostics_export import router as diagnostics_export_router
from app.knowledge.approaches import router as approaches_router
from app.auth.auth import get_current_user
from app.auth.auth_routes import router as auth_router
from app.chat.chat_attachments import router as chat_attachments_router
from app.chat.chat_branches import select_branch_variant
from app.core.config import settings
from app.core import health
from app.chat.conversation_routes import router as conversation_router
from app.chat.conversations import message_payload as _message_payload, permanently_delete_conversation
from app.auth.csrf import verify_csrf
from app.core.database import SessionLocal, engine, get_db, init_database
from app.core.diagnostic_context import DiagnosticContext, diagnostic_scope
from app.core.errors import AppError
from app.generation.generation_runs import interrupt_orphaned_generation_runs
from app.generation.generation_routes import router as generation_router
from app.generation.generation_tasks import _log_interrupted_generation_runs, generation_task_manager
from app.chat.memory_tasks import memory_task_manager
from app.chat.memory import run_memory_db
from app.chat.memory_extractions import interrupt_memory_extractions
from app.knowledge.knowledge import (
	purge_expired_knowledge_items,
	router as knowledge_router,
)
from app.core.models import Conversation, Message, User, utc_now
from app.core.observability import configure_observability_logging, shutdown_observability_writers, log_technical_event, diagnostic_id
from app.core.telemetry_maintenance import start_maintenance, stop_maintenance
from app.auth.profile import router as profile_router
from app.projects.routes import router as projects_router
from app.chat.ratings import router as ratings_router
from app.documents.storage import get_file_storage
from app.documents.io_tasks import drain_task


logger = logging.getLogger("velorian")
TRASH_RETENTION = timedelta(days=30)
TRASH_CLEANUP_INTERVAL_SECONDS = 60

REQUESTS_TOTAL = Counter("velorian_http_requests_total", "HTTP requests", ["method", "route", "status"])
REQUEST_DURATION = Histogram("velorian_http_request_duration_seconds", "HTTP request duration", ["method", "route"])


def _request_id(request: Request) -> str:
	return getattr(request.state, "request_id", str(uuid4()))


def _error_payload(code: str, message: str, request_id: str, details: dict | None = None) -> dict:
	error = {"code": code, "message": message, "request_id": request_id}
	if details:
		error["details"] = details
	return {"error": error}


async def purge_expired_conversations(db: Session, now: datetime | None = None) -> None:
	cutoff = (now or utc_now()) - TRASH_RETENTION
	conversation_ids = list(db.scalars(select(Conversation.id).where(
		Conversation.deleted_at.is_not(None),
		Conversation.deleted_at <= cutoff,
	)))
	for conversation_id in conversation_ids:
		conversation = db.get(Conversation, conversation_id)
		if conversation is None:
			continue
		try:
			await permanently_delete_conversation(db, conversation)
		except Exception:
			logger.exception("Expired conversation cleanup failed: conversation_id=%s", conversation_id)


async def _trash_cleanup_loop() -> None:
	while True:
		try:
			if settings.recovery_hold_active:
				await asyncio.sleep(TRASH_CLEANUP_INTERVAL_SECONDS)
				continue
			with SessionLocal() as db:
				await purge_expired_conversations(db)
				await purge_expired_knowledge_items(db)
		except asyncio.CancelledError:
			raise
		except Exception:
			logger.exception("Trash cleanup cycle failed")
		await asyncio.sleep(TRASH_CLEANUP_INTERVAL_SECONDS)


@asynccontextmanager
async def lifespan(_app: FastAPI):
	settings.validate_observability()
	try:
		async with _application_lifespan(_app):
			yield
	finally:
		try:
			await drain_task(asyncio.create_task(stop_maintenance(settings.observability_shutdown_timeout_seconds)))
		finally:
			await drain_task(asyncio.create_task(shutdown_observability_writers()))


@asynccontextmanager
async def _application_lifespan(_app: FastAPI):
	_app.state.initialized = False
	settings.validate_file_limits()
	settings.validate_ai_controls()
	settings.validate_generation_timeouts()
	settings.validate_production()
	try:
		configure_observability_logging()
	except (OSError, RuntimeError) as error:
		logger.warning(
			"Observability JSONL logging unavailable: error_type=%s",
			type(error).__name__,
		)
	if settings.file_storage_driver == "local":
		settings.upload_dir.mkdir(parents=True, exist_ok=True)
	get_file_storage()
	if settings.database_url.startswith("sqlite"):
		Path(settings.database_url.removeprefix("sqlite:///")).parent.mkdir(parents=True, exist_ok=True)
	if settings.is_production and settings.auth_secret == "velorian-development-secret-change-me":
		raise RuntimeError("AUTH_SECRET must be changed in production")
	init_database()
	start_maintenance(engine,settings)
	interrupted_run_ids = interrupt_orphaned_generation_runs()
	if interrupted_run_ids:
		_log_interrupted_generation_runs(interrupted_run_ids)
		logger.warning(
			"Recovered unfinished generations from the previous process: count=%s",
			len(interrupted_run_ids),
		)
	logger.info("Generation task manager is running in single-backend-worker mode")
	def recover_memory():
		with SessionLocal() as db:
			return interrupt_memory_extractions(db)
	await run_memory_db(recover_memory)
	memory_task_manager.start()
	cleanup_task = asyncio.create_task(_trash_cleanup_loop())
	_app.state.initialized = True
	health.INITIALIZED.set(1)
	log_technical_event("info", "APPLICATION_READY")
	try:
		yield
	finally:
		_app.state.initialized = False
		health.INITIALIZED.set(0)
		log_technical_event("info", "APPLICATION_SHUTDOWN")
		await drain_task(asyncio.create_task(_stop_producers(cleanup_task)))


async def _stop_producers(cleanup_task):
	await generation_task_manager.shutdown(grace_seconds=25)
	await generation_task_manager.drain()
	await memory_task_manager.shutdown()
	cleanup_task.cancel()
	with suppress(asyncio.CancelledError):
		await cleanup_task
	close_gemini = getattr(chat_providers.gemini_client, "aclose", None)
	if close_gemini is not None:
		await close_gemini()


app = FastAPI(title=settings.app_name, lifespan=lifespan)
app.include_router(admin_users_router)
app.include_router(admin_analytics_router)
app.include_router(generation_timeline_router)
app.include_router(admin_observability_router)
app.include_router(diagnostics_export_router)
app.include_router(profile_router)
app.include_router(ratings_router)
app.include_router(knowledge_router)
app.include_router(approaches_router)
app.include_router(chat_attachments_router)
app.include_router(projects_router)
app.add_middleware(
	CORSMiddleware,
	allow_origins=list(settings.cors_origins),
	allow_credentials=True,
	allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
	allow_headers=["Content-Type", "X-Request-ID", "X-CSRF-Token"],
)


@app.middleware("http")
async def observability_middleware(request: Request, call_next):
	with diagnostic_scope(DiagnosticContext.for_request()) as context:
		request.state.diagnostic_context = context
		return await _observability_http(request, call_next)


async def _observability_http(request: Request, call_next):
	request.state.request_id = request.headers.get("X-Request-ID") or str(uuid4())
	started = time.perf_counter()
	status_code = 500
	try:
		try:
			verify_csrf(request)
		except AppError as error:
			status_code = error.status_code
			from app.core.security_audit import denial
			await denial("security.csrf_rejected", error_code=error.code)
			return JSONResponse(
				status_code=error.status_code,
				content=_error_payload(error.code, error.message, _request_id(request)),
				headers={"X-Request-ID": _request_id(request)},
			)
		response = await call_next(request)
		status_code = response.status_code
		response.headers["X-Request-ID"] = request.state.request_id
		return response
	finally:
		route = request.scope.get("route")
		route_path = getattr(route, "path", "unmatched")
		duration_ms = round((time.perf_counter() - started) * 1000, 2)
		REQUESTS_TOTAL.labels(request.method, route_path, str(status_code)).inc()
		REQUEST_DURATION.labels(request.method, route_path).observe(duration_ms / 1000)
		logger.info(json.dumps({
			"event": "HTTP_REQUEST",
			"timestamp": utc_now().isoformat(),
			"requestId": diagnostic_id(_request_id(request)),
			"method": request.method,
			"endpoint": route_path,
			"statusCode": status_code,
			"durationMs": duration_ms,
		}, ensure_ascii=False))
		with diagnostic_scope(request.state.diagnostic_context):
			log_technical_event(
				"info" if status_code < 500 else "error",
				"HTTP_REQUEST",
				correlation_id=diagnostic_id(_request_id(request)),
				endpoint=route_path,
				status=str(status_code),
				latency_ms=duration_ms,
			)


@app.exception_handler(AppError)
async def app_error_handler(request: Request, error: AppError):
	if error.status_code in {401, 403}:
		from app.core.security_audit import denial
		kind = "security.authentication" if error.code == "INVALID_CREDENTIALS" else "security.access_denied"
		await denial(kind, actor_user_id=getattr(request.state, "security_actor_user_id", None), error_code=error.code)
	logger.warning(
		"Application error: code=%s status=%s request_id=%s",
		error.code,
		error.status_code,
		diagnostic_id(_request_id(request)),
	)
	log_technical_event(
		"warning" if error.status_code < 500 else "error",
		"APPLICATION_ERROR",
		correlation_id=diagnostic_id(_request_id(request)),
		endpoint=getattr(request.scope.get("route"), "path", "unmatched"),
		status=str(error.status_code),
		error_code=error.code,
	)
	return JSONResponse(status_code=error.status_code, content=_error_payload(error.code, error.message, _request_id(request), error.details))


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, error: RequestValidationError):
	safe_errors = [{"location": item.get("loc"), "type": item.get("type")} for item in error.errors()]
	logger.warning("Validation error: request_id=%s errors=%s", _request_id(request), safe_errors)
	details = None
	if request.url.path in {f"{settings.api_prefix}/auth/register", f"{settings.api_prefix}/auth/login"}:
		messages = {
			"identifier": "Введите корректный email или логин",
			"login": "Введите корректный логин без пробелов и символа @",
			"email": "Введите корректный email",
			"password": "Пароль должен содержать от 8 до 128 символов",
		}
		field_errors = {
			field: messages[field]
			for item in error.errors()
			if (field := str(item.get("loc", ("",))[-1])) in messages
		}
		if field_errors:
			details = {"fieldErrors": field_errors}
	return JSONResponse(status_code=422, content=_error_payload(
		"VALIDATION_ERROR", "Проверьте корректность переданных данных", _request_id(request), details,
	))


@app.exception_handler(HTTPException)
async def http_error_handler(request: Request, error: HTTPException):
	message = error.detail if isinstance(error.detail, str) else "Ошибка HTTP-запроса"
	logger.warning("HTTP error: status=%s request_id=%s", error.status_code, diagnostic_id(_request_id(request)))
	return JSONResponse(status_code=error.status_code, content=_error_payload("HTTP_ERROR", message, _request_id(request)))


@app.exception_handler(Exception)
async def unexpected_error_handler(request: Request, error: Exception):
	diagnostic = {
		"event": "UNHANDLED_REQUEST_ERROR",
		"timestamp": utc_now().isoformat(),
		"requestId": diagnostic_id(_request_id(request)),
		"method": request.method,
		"endpoint": getattr(request.scope.get("route"), "path", "unmatched"),
		"errorType": type(error).__name__,
	}
	if settings.is_production:
		logger.error(json.dumps(diagnostic, ensure_ascii=False))
	else:
		diagnostic["cause"] = str(error)
		logger.exception(json.dumps(diagnostic, ensure_ascii=False))
	with diagnostic_scope(getattr(request.state, "diagnostic_context", None)):
		log_technical_event(
			"error",
			"UNHANDLED_REQUEST_ERROR",
			correlation_id=diagnostic_id(_request_id(request)),
			endpoint=getattr(request.scope.get("route"), "path", "unmatched"),
			status="error",
			error_code=type(error).__name__,
		)
	return JSONResponse(status_code=500, content=_error_payload("INTERNAL_ERROR", "Внутренняя ошибка сервера", _request_id(request)))


@app.get("/health/live", tags=["monitoring"])
def health_live():
	return {"status": "ok"}


@app.get(f"{settings.api_prefix}/health", tags=["monitoring"])
def api_health():
	return {"status": "ok"}


@app.get(f"{settings.api_prefix}/config", tags=["configuration"])
def public_config():
	providers = chat_providers._chat_providers()
	models = chat_providers._chat_model_specs()
	return {
		"attachmentLimits": {
			"maxAttachments": settings.max_files,
			"maxFileSize": settings.max_file_size,
			"maxTotalSize": settings.max_total_file_size,
		},
		"aiModels": [
			{
				"id": model.id,
				"name": model.name,
				"description": model.description,
				"provider": model.provider,
				"badge": model.badge,
				"available": providers.model_available(model),
			}
			for model in models.values()
		],
		"defaultAiModelId": providers.default_model_id(),
	}


@app.get("/health/ready", tags=["monitoring"])
async def health_ready():
	available = await health.ready(getattr(app.state, 'initialized', False))
	return JSONResponse(status_code=200 if available else 503,
		content={'status': 'ready' if available else 'not_ready'})


@app.get("/metrics", tags=["monitoring"])
async def metrics():
	await health.ready(getattr(app.state, 'initialized', False))
	health.runtime_metrics()
	return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


app.include_router(auth_router)
app.include_router(conversation_router)
app.include_router(generation_router)


@app.patch(f"{settings.api_prefix}/messages/{{message_id}}/activate", tags=["chat"])
def activate_message_branch(message_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
	message = db.scalar(
		select(Message)
		.join(Conversation, Conversation.id == Message.conversation_id)
		.where(Message.id == message_id, Message.role == "user", Conversation.user_id == user.id)
	)
	if message is None:
		raise AppError(404, "MESSAGE_NOT_FOUND", "Версия сообщения не найдена")
	branch_group_id = message.branch_group_id or message.id
	select_branch_variant(db, message.conversation_id, branch_group_id, message.id)
	conversation = db.get(Conversation, message.conversation_id)
	if conversation is not None:
		conversation.updated_at = utc_now()
	db.commit()
	return {"message": _message_payload(message)}


@app.get("/", tags=["monitoring"])
def root():
	return {"status": "Velorian API is running", "docs": "/docs"}
