import asyncio
import logging
import mimetypes
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

from fastapi import APIRouter, Depends, Request, Response, UploadFile
from groq import APIConnectionError, APIStatusError, APITimeoutError, AsyncGroq
from prometheus_client import Counter
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.providers.paid_calls import completion as paid_completion
from app.providers.ai_usage import AIInteractionStatus, AITaskType, _log_ai_usage
from app.auth.auth import get_current_user
from app.core.config import settings
from app.chat.conversations import EMOJI_PATTERN, attachment_payload
from app.core.database import SessionLocal, get_db
from app.core.errors import AppError
from app.documents.processing import process_file
from app.documents.file_processing import ExtractedFile, is_image_file, validate_file_name
from app.providers.groq_diagnostics import is_groq_provider_error, log_groq_api_error
from app.documents.markdown_files import split_markdown_title, unique_markdown_file_name
from app.core.models import Attachment, Conversation, DocumentChunk, KnowledgeItem, Message, User, utc_now
from app.core.observability import record_activity_event
from app.knowledge.rag import chunk_text
from app.documents.storage import FileStorage, build_storage_key, get_file_storage


router = APIRouter(prefix=settings.api_prefix)
logger = logging.getLogger("velorian")
VISION_REQUESTS_TOTAL = Counter("velorian_vision_requests_total", "Vision preprocessing requests", ["status"])

FILE_BLOCK_PATTERN = re.compile(r"```file:([^\n`]+)\n([\s\S]*?)\n```", re.IGNORECASE)
CODE_BLOCK_PATTERN = re.compile(r"```([\w#+.-]*)\n([\s\S]*?)\n```")
RUSSIAN_FILE_NOUN_PATTERN = r"(?:файл(?:ы|а|ов|ом|ами|ах)?|документ(?:ы|а|ов|ом|ами|ах)?)"
FILE_REQUEST_PATTERN = re.compile(
	rf"(?:создай|сделай|подготовь|сгенерируй)\s+(?:мне\s+)?(?:текстов\w*\s+|кодов\w*\s+)?{RUSSIAN_FILE_NOUN_PATTERN}\b"
	rf"|(?:сохрани|запиши|выгрузи|экспортируй)\b.{{0,80}}\b(?:в|как)\s+(?:отдельн\w*\s+)?{RUSSIAN_FILE_NOUN_PATTERN}\b"
	r"|(?:создай|сделай|подготовь|сохрани|запиши)\b.{0,80}\b[\w.-]+\.[a-zA-Z0-9]{1,10}\b"
	rf"|(?:дай|отдай|предоставь|пришли)\b.{{0,80}}\b{RUSSIAN_FILE_NOUN_PATTERN}\b"
	rf"|(?:нужен|нужна|нужно|хочу\s+получить)\b.{{0,80}}\b{RUSSIAN_FILE_NOUN_PATTERN}\b"
	r"|(?:сделай|подготовь|сохрани|запиши|выгрузи|экспортируй|дай|предоставь)\b.{0,80}\b(?:csv|json|markdown|md|pdf|docx|xlsx)\b"
	r"|\b(?:create|generate)\s+(?:(?:a|the)\s+)?(?:files?|documents?)\b"
	r"|\b(?:save|write|export)\b.{0,80}\b(?:to|as)\s+(?:(?:a|the)\s+)?(?:files?|documents?)\b",
	re.IGNORECASE,
)
LANGUAGE_EXTENSIONS = {
	"bash": ".sh", "c": ".c", "cpp": ".cpp", "csharp": ".cs", "css": ".css", "go": ".go",
	"html": ".html", "java": ".java", "javascript": ".js", "js": ".js", "json": ".json",
	"jsx": ".jsx", "kotlin": ".kt", "markdown": ".md", "md": ".md", "php": ".php",
	"python": ".py", "py": ".py", "ruby": ".rb", "rust": ".rs", "scss": ".scss",
	"sql": ".sql", "swift": ".swift", "typescript": ".ts", "ts": ".ts", "tsx": ".tsx",
	"xml": ".xml", "yaml": ".yaml", "yml": ".yml",
}

PendingAttachmentFiles = list[tuple[FileStorage, str]]


@asynccontextmanager
async def pending_message_attachments(db: Session) -> AsyncIterator[PendingAttachmentFiles]:
	"""Compensate only newly allocated files when message/run creation fails."""
	pending_files: PendingAttachmentFiles = []
	try:
		yield pending_files
	except BaseException:
		try:
			db.rollback()
		except Exception as error:
			logger.warning("Message rollback failed: error_type=%s", type(error).__name__)
		if pending_files:
			keys = {key for _storage, key in pending_files}
			try:
				# A commit error can have an uncertain outcome. Never delete a referenced object.
				with SessionLocal() as verification:
					referenced = set(verification.scalars(select(Attachment.storage_key).where(Attachment.storage_key.in_(keys))))
					for column in (KnowledgeItem.storage_key, KnowledgeItem.current_storage_key):
						referenced.update(verification.scalars(select(column).where(column.in_(keys))))
			except Exception as error:
				logger.warning("Attachment rollback reference check failed: error_type=%s", type(error).__name__)
			else:
				for storage, key in reversed(pending_files):
					if key in referenced:
						continue
					try:
						await storage.delete(key)
					except Exception as error:
						logger.warning("Attachment rollback cleanup failed: storage_key=%s error_type=%s", key, type(error).__name__)
		raise


def prepare_message_attachments(
	prompt: str,
	files: list[UploadFile],
	*,
	retry_message_id: str | None,
) -> tuple[str, tuple[str, bytes] | None]:
	automatic_paste: tuple[str, bytes] | None = None
	if len(prompt) > settings.user_message_inline_char_limit and not retry_message_id:
		content = prompt.encode("utf-8")
		if len(content) > settings.max_file_size:
			raise AppError(413, "FILE_SIZE_LIMIT_EXCEEDED", "Вставленный текст слишком большой для автоматического файла", {
				"actualSize": len(content), "maximumSize": settings.max_file_size,
			})
		name = f"pasted-text-{utc_now().strftime('%Y-%m-%d-%H%M%S')}.txt"
		automatic_paste = (name, content)
		prompt = ""
	if len(files) + (1 if automatic_paste else 0) > settings.max_files:
		raise AppError(413, "ATTACHMENT_COUNT_LIMIT_EXCEEDED", f"Можно загрузить не более {settings.max_files} файлов", {
			"actualAttachments": len(files) + (1 if automatic_paste else 0), "maximumAttachments": settings.max_files,
		})
	return prompt, automatic_paste


async def _read_upload(upload: UploadFile, total_size: int) -> tuple[bytes, int]:
	chunks: list[bytes] = []
	file_size = 0
	while chunk := await upload.read(1024 * 1024):
		file_size += len(chunk)
		total_size += len(chunk)
		if file_size > settings.max_file_size:
			raise AppError(413, "FILE_SIZE_LIMIT_EXCEEDED", f"Файл {upload.filename or 'Без имени'} превышает лимит", {
				"fileName": upload.filename or "Без имени", "actualSize": file_size, "maximumSize": settings.max_file_size,
			})
		if total_size > settings.max_total_file_size:
			raise AppError(413, "ATTACHMENTS_TOTAL_SIZE_LIMIT_EXCEEDED", "Общий размер файлов превышает лимит", {
				"actualTotalSize": total_size, "maximumTotalSize": settings.max_total_file_size,
			})
		chunks.append(chunk)
	return b"".join(chunks), total_size


async def _extract_file(
	file_name: str,
	content_type: str,
	content: bytes,
	*,
	client: AsyncGroq | None,
	user_id: str | None = None,
	conversation_id: str | None = None,
	correlation_id: str | None = None,
) -> ExtractedFile:
	local_result = await process_file(file_name, content_type, content,
		prepare_image=settings.enable_vision and client is not None and is_image_file(file_name, content_type))
	if not settings.enable_vision or client is None or not is_image_file(file_name, content_type):
		return local_result

	try:
		task_type: AITaskType = "knowledge"
		prompt_version = "vision:v1"
		data_url = local_result.data_url
		completion_options = {
			"model": settings.groq_vision_model,
			"messages": [{
				"role": "user",
				"content": [
					{"type": "text", "text": "Подробно опиши изображение на русском языке. Извлеки весь читаемый текст и важные факты, чтобы описание можно было использовать для поиска по документам."},
					{"type": "image_url", "image_url": {"url": data_url}},
				],
			}],
			"max_completion_tokens": 1400,
			"stream": False,
		}
		started = time.perf_counter()
		usage_event_id = str(uuid4())
		completion = None
		status: AIInteractionStatus = "error"
		try:
			completion = await paid_completion(client.chat.completions.create, completion_options,
				user_id=user_id, correlation_id=correlation_id, purpose="vision", event_id=usage_event_id)
			status = "success"
		except asyncio.CancelledError:
			status = "cancelled"
			raise
		except (APIStatusError, APIConnectionError, APITimeoutError) as error:
			log_groq_api_error(
				logger,
				error,
				purpose="vision",
				task_type=task_type,
				provider="groq",
				model=settings.groq_vision_model,
				latency_ms=(time.perf_counter() - started) * 1000,
				request_options=completion_options,
			)
			raise
		finally:
			_log_ai_usage(
				completion,
				purpose="vision",
				task_type=task_type,
				provider="groq",
				model=settings.groq_vision_model,
				prompt_version=prompt_version,
				reasoning_effort=None,
				status=status,
				latency_ms=(time.perf_counter() - started) * 1000,
				event_id=usage_event_id,
				user_id=user_id,
				conversation_id=conversation_id,
				correlation_id=correlation_id,
			)
		vision_text = completion.choices[0].message.content if completion.choices else ""
		if not isinstance(vision_text, str) or not vision_text.strip():
			VISION_REQUESTS_TOTAL.labels("empty").inc()
			return local_result
		parts = [f"Визуальное описание:\n{vision_text.strip()}"]
		if local_result.text:
			parts.append(f"Текст локального OCR:\n{local_result.text}")
		VISION_REQUESTS_TOTAL.labels("success").inc()
		return ExtractedFile("\n\n".join(parts), "ready")
	except Exception as error:
		if is_groq_provider_error(error):
			logger.warning(
				"Vision preprocessing unavailable; falling back to local OCR: error_type=%s status=%s",
				type(error).__name__,
				getattr(error, "status_code", None),
			)
		else:
			logger.warning("Vision preprocessing unavailable; falling back to local OCR", exc_info=True)
		VISION_REQUESTS_TOTAL.labels("fallback").inc()
		return local_result


async def _store_extracted_attachment(
	db: Session,
	user_id: str,
	message: Message,
	file_name: str,
	content_type: str,
	content: bytes,
	extracted: ExtractedFile,
	pending_files: PendingAttachmentFiles,
) -> None:
	attachment_id = str(uuid4())
	storage_key = build_storage_key(user_id, "conversations", message.conversation_id, message.id)
	storage = get_file_storage()
	pending_files.append((storage, storage_key))
	await storage.save(storage_key, content, content_type)
	attachment = Attachment(
		id=attachment_id,
		conversation_id=message.conversation_id,
		message_id=message.id,
		name=file_name,
		content_type=content_type,
		size=len(content),
		storage_path="",
		storage_key=storage_key,
		extracted_text=extracted.text,
		extraction_status=extracted.status,
	)
	db.add(attachment)
	db.flush()
	for position, content_chunk in enumerate(chunk_text(extracted.text)):
		db.add(DocumentChunk(
			conversation_id=message.conversation_id,
			attachment_id=attachment.id,
			position=position,
			content=content_chunk,
		))


async def prepare_project_attachments(user_id: str, conversation_id: str, files: list[UploadFile],
	automatic_paste: tuple[str, bytes] | None, *, client: AsyncGroq | None, request_id: str) -> list[tuple]:
	"""Perform OCR/Vision before opening the project message transaction."""
	prepared = []
	total_size = 0
	for upload in files:
		file_name = validate_file_name(upload.filename or "")
		try:
			content, total_size = await _read_upload(upload, total_size)
			content_type = upload.content_type or "application/octet-stream"
			extracted = await _extract_file(file_name, content_type, content, client=client,
				user_id=user_id, conversation_id=conversation_id, correlation_id=request_id)
		except Exception as error:
			if isinstance(error, AppError):
				raise
			raise AppError(422, "FILE_PROCESSING_FAILED", f"Не удалось обработать файл {file_name}") from error
		finally:
			await upload.close()
		prepared.append((file_name, content_type, content, extracted))
	if automatic_paste is not None:
		file_name, content = automatic_paste
		total_size += len(content)
		if total_size > settings.max_total_file_size:
			raise AppError(413, "ATTACHMENTS_TOTAL_SIZE_LIMIT_EXCEEDED", "Общий размер файлов превышает лимит", {
				"actualTotalSize": total_size, "maximumTotalSize": settings.max_total_file_size})
		extracted = await _extract_file(file_name, "text/plain", content, client=client,
			user_id=user_id, conversation_id=conversation_id, correlation_id=request_id)
		prepared.append((file_name, "text/plain", content, extracted))
	return prepared


async def store_message_attachments(
	db: Session,
	user_id: str,
	message: Message,
	files: list[UploadFile],
	automatic_paste: tuple[str, bytes] | None,
	*,
	client: AsyncGroq | None,
	request_id: str,
	pending_files: PendingAttachmentFiles,
	prepared_attachments: list[tuple] | None = None,
) -> None:
	if prepared_attachments is not None:
		for file_name, content_type, content, extracted in prepared_attachments:
			await _store_extracted_attachment(db, user_id, message, file_name, content_type, content, extracted, pending_files)
		return
	total_size = 0
	for upload in files:
		file_name = validate_file_name(upload.filename or "")
		try:
			content, total_size = await _read_upload(upload, total_size)
			content_type = upload.content_type or "application/octet-stream"
			extracted = await _extract_file(
				file_name,
				content_type,
				content,
				client=client,
				user_id=user_id,
				conversation_id=message.conversation_id,
				correlation_id=request_id,
			)
		except Exception as error:
			if isinstance(error, AppError):
				raise
			raise AppError(422, "FILE_PROCESSING_FAILED", f"Не удалось обработать файл {file_name}") from error
		finally:
			await upload.close()
		await _store_extracted_attachment(db, user_id, message, file_name, content_type, content, extracted, pending_files)

	if automatic_paste is not None:
		file_name, content = automatic_paste
		total_size += len(content)
		if total_size > settings.max_total_file_size:
			raise AppError(413, "ATTACHMENTS_TOTAL_SIZE_LIMIT_EXCEEDED", "Общий размер файлов превышает лимит", {
				"actualTotalSize": total_size, "maximumTotalSize": settings.max_total_file_size,
			})
		extracted = await _extract_file(
			file_name,
			"text/plain",
			content,
			client=client,
			user_id=user_id,
			conversation_id=message.conversation_id,
			correlation_id=request_id,
		)
		await _store_extracted_attachment(db, user_id, message, file_name, "text/plain", content, extracted, pending_files)


async def _read_attachment(attachment: Attachment, storage: FileStorage | None = None) -> bytes:
	if attachment.storage_key:
		if storage is None:
			storage = get_file_storage()
		return await storage.get(attachment.storage_key)
	return await asyncio.to_thread(Path(attachment.storage_path).read_bytes)


async def copy_message_attachments(
	db: Session, user_id: str, source: Message, target: Message, *, pending_files: PendingAttachmentFiles,
) -> None:
	storage = get_file_storage()
	for source_attachment in source.attachments:
		content = await _read_attachment(source_attachment, storage)
		attachment_id = str(uuid4())
		storage_key = build_storage_key(user_id, "conversations", target.conversation_id, target.id)
		pending_files.append((storage, storage_key))
		await storage.save(storage_key, content, source_attachment.content_type)
		db.add(Attachment(
			id=attachment_id,
			conversation_id=target.conversation_id,
			message_id=target.id,
			name=source_attachment.name,
			content_type=source_attachment.content_type,
			size=source_attachment.size,
			storage_path="",
			storage_key=storage_key,
			extracted_text=source_attachment.extracted_text,
			extraction_status=source_attachment.extraction_status,
		))


def _sanitize_markdown_headings(content: str) -> str:
	lines: list[str] = []
	in_code_block = False
	for line in content.splitlines():
		if line.lstrip().startswith("```"):
			in_code_block = not in_code_block
		if not in_code_block:
			match = re.match(r"^(\s{0,3}#{1,6})[\s\u00a0\u202f]+(.+)$", line)
			if match:
				heading = re.sub(r"([0-9])\uFE0F?\u20E3", r"\1.", match.group(2))
				heading = EMOJI_PATTERN.sub("", heading)
				line = f"{match.group(1)} {re.sub(r'\s+', ' ', heading).strip()}"
		lines.append(line)
	return "\n".join(lines)


def _sanitize_generated_name(name: str, fallback: str) -> str:
	name = Path(name.strip()).name
	name = re.sub(r"[^\w.()+#-]+", "_", name, flags=re.UNICODE).strip("._")
	return (name or fallback)[:120]


def _requested_file_name(prompt: str, answer: str) -> tuple[str, str] | None:
	if not FILE_REQUEST_PATTERN.search(prompt):
		return None
	requested_name = re.search(r"([\w.-]+\.[a-zA-Z0-9]{1,10})", prompt)
	code_match = CODE_BLOCK_PATTERN.search(answer)
	if code_match:
		language, content = code_match.groups()
		extension = LANGUAGE_EXTENSIONS.get(language.lower(), ".txt")
		fallback = f"velorian_generated{extension}"
		return _sanitize_generated_name(requested_name.group(1) if requested_name else fallback, fallback), content
	return _sanitize_generated_name(requested_name.group(1) if requested_name else "velorian_response.md", "velorian_response.md"), answer


def _file_blocks_as_markdown(answer: str) -> str:
	extension_languages = {
		".bash": "bash", ".c": "c", ".cpp": "cpp", ".cs": "csharp", ".css": "css", ".go": "go",
		".html": "html", ".java": "java", ".js": "javascript", ".json": "json", ".jsx": "jsx",
		".kt": "kotlin", ".md": "markdown", ".php": "php", ".py": "python", ".rb": "ruby",
		".rs": "rust", ".scss": "scss", ".sh": "bash", ".sql": "sql", ".swift": "swift",
		".ts": "typescript", ".tsx": "tsx", ".xml": "xml", ".yaml": "yaml", ".yml": "yaml",
	}

	def replace(match: re.Match[str]) -> str:
		name, content = match.groups()
		language = extension_languages.get(Path(name.strip()).suffix.lower(), "text")
		return f"```{language}\n{content}\n```"

	return FILE_BLOCK_PATTERN.sub(replace, answer)


def extract_generated_files(answer: str, prompt: str) -> tuple[str, list[tuple[str, str]]]:
	if not FILE_REQUEST_PATTERN.search(prompt):
		return _sanitize_markdown_headings(_file_blocks_as_markdown(answer)), []
	files = [(_sanitize_generated_name(name, "velorian_generated.txt"), content) for name, content in FILE_BLOCK_PATTERN.findall(answer)]
	clean_answer = FILE_BLOCK_PATTERN.sub("", answer).strip()
	if not files:
		requested = _requested_file_name(prompt, answer)
		if requested:
			files.append(requested)
	if files and not clean_answer:
		clean_answer = "Файл подготовлен. Его можно скачать ниже."
	return _sanitize_markdown_headings(clean_answer), files


async def store_generated_files(db: Session, user_id: str, conversation_id: str, message: Message, files: list[tuple[str, str]]) -> list[str]:
	if len(files) > settings.max_files:
		raise AppError(413, "ATTACHMENT_COUNT_LIMIT_EXCEEDED", f"Можно создать не более {settings.max_files} файлов за один ответ", {
			"actualAttachments": len(files), "maximumAttachments": settings.max_files,
		})
	prepared: list[tuple[str, str, bytes, str]] = []
	total_size = 0
	for name, content in files:
		data = content.encode("utf-8")
		if len(data) > settings.max_file_size:
			raise AppError(413, "FILE_SIZE_LIMIT_EXCEEDED", f"Созданный файл {name} превышает допустимый размер", {
				"actualSize": len(data), "maximumSize": settings.max_file_size,
			})
		total_size += len(data)
		prepared.append((name, content, data, mimetypes.guess_type(name)[0] or "text/plain"))
	if total_size > settings.max_total_file_size:
		raise AppError(413, "ATTACHMENTS_TOTAL_SIZE_LIMIT_EXCEEDED", "Общий размер созданных файлов превышает лимит", {
			"actualSize": total_size, "maximumSize": settings.max_total_file_size,
		})

	storage = get_file_storage()
	stored_keys: list[str] = []
	try:
		for name, content, data, content_type in prepared:
			attachment_id = str(uuid4())
			storage_key = build_storage_key(user_id, "conversations", conversation_id, message.id)
			await storage.save(storage_key, data, content_type)
			stored_keys.append(storage_key)
			db.add(Attachment(
				id=attachment_id,
				conversation_id=conversation_id,
				message_id=message.id,
				name=name,
				content_type=content_type,
				size=len(data),
				storage_path="",
				storage_key=storage_key,
				extracted_text=content,
				extraction_status="generated",
			))
	except Exception:
		for storage_key in stored_keys:
			try:
				await storage.delete(storage_key)
			except Exception:
				logger.exception("Generated file cleanup failed: storage_key=%s", storage_key)
		raise
	return stored_keys


async def delete_generated_files(storage_keys: list[str]) -> None:
	storage = get_file_storage()
	for storage_key in storage_keys:
		with suppress(Exception):
			await storage.delete(storage_key)


class MarkdownFilePayload(BaseModel):
	name: str | None = Field(default=None, max_length=255)


@router.post("/messages/{message_id}/markdown-file", tags=["messages"])
async def create_message_markdown_file(
	request: Request,
	message_id: str,
	payload: MarkdownFilePayload,
	user: User = Depends(get_current_user),
	db: Session = Depends(get_db),
):
	message = db.scalar(
		select(Message)
		.options(selectinload(Message.attachments))
		.join(Conversation, Conversation.id == Message.conversation_id)
		.where(Message.id == message_id, Message.role == "assistant", Conversation.user_id == user.id)
	)
	if message is None:
		raise AppError(404, "MESSAGE_NOT_FOUND", "Ответ не найден")
	if message.status != "done":
		raise AppError(409, "MESSAGE_NOT_READY", "Ответ ещё не готов")
	if not message.content.strip():
		raise AppError(422, "EMPTY_ASSISTANT_RESPONSE", "Пустой ответ нельзя превратить в файл")
	extracted_title, content = split_markdown_title(message.content)
	data = content.encode("utf-8")
	if len(data) > settings.max_file_size:
		raise AppError(413, "FILE_SIZE_LIMIT_EXCEEDED", "Ответ превышает допустимый размер файла", {
			"actualSize": len(data), "maximumSize": settings.max_file_size,
		})

	existing_generated = next(
		(item for item in message.attachments if item.extraction_status == "generated_markdown"),
		None,
	)
	if existing_generated is not None:
		return {"attachment": attachment_payload(existing_generated), "created": False}

	requested_title = payload.name or extracted_title
	owned_names = set(db.scalars(
		select(Attachment.name)
		.join(Conversation, Conversation.id == Attachment.conversation_id)
		.where(Conversation.user_id == user.id)
	))
	name = unique_markdown_file_name(requested_title, owned_names)
	attachment_id = str(uuid4())
	storage_key = build_storage_key(user.id, "conversations", message.conversation_id, message.id)
	storage = get_file_storage()
	try:
		await storage.save(storage_key, data, "text/markdown")
		attachment = Attachment(
			id=attachment_id,
			conversation_id=message.conversation_id,
			message_id=message.id,
			name=name,
			content_type="text/markdown",
			size=len(data),
			storage_path="",
			storage_key=storage_key,
			extracted_text=content,
			extraction_status="generated_markdown",
		)
		db.add(attachment)
		db.commit()
	except Exception:
		db.rollback()
		try:
			await storage.delete(storage_key)
		except Exception:
			logger.exception("Generated Markdown cleanup failed: storage_key=%s", storage_key)
		raise
	record_activity_event(
		user_id=user.id,
		event_type="file.generated",
		resource_type="attachment",
		resource_id=attachment.id,
		correlation_id=getattr(request.state, "request_id", str(uuid4())),
	)
	return {"attachment": attachment_payload(attachment), "created": True}


@router.get("/attachments/{attachment_id}", tags=["attachments"])
async def download_attachment(
	attachment_id: str,
	download: bool = False,
	user: User = Depends(get_current_user),
	db: Session = Depends(get_db),
):
	attachment = db.scalar(
		select(Attachment)
		.join(Conversation, Conversation.id == Attachment.conversation_id)
		.where(Attachment.id == attachment_id, Conversation.user_id == user.id)
	)
	if attachment is None:
		raise AppError(404, "ATTACHMENT_NOT_FOUND", "Файл не найден")
	try:
		content = await _read_attachment(attachment)
	except (FileNotFoundError, OSError):
		raise AppError(404, "ATTACHMENT_MISSING", "Файл отсутствует в хранилище")
	disposition = "attachment" if download else "inline"
	return Response(content, media_type=attachment.content_type, headers={"Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(attachment.name)}"})
