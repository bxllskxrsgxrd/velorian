import asyncio
import logging
import re
from contextlib import suppress
from pathlib import Path

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, selectinload

from app.core.config import settings
from app.core.errors import AppError
from app.core.models import Attachment, Conversation, KnowledgeItem, Message
from app.documents.consistency import compensate
from app.documents.storage import build_storage_key, get_file_storage


logger = logging.getLogger("velorian")
EMOJI_PATTERN = re.compile(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u20E3]")


def clean_title(source: str) -> str:
	title = re.sub(r"[`#*_~>\[\]{}]", " ", source)
	title = EMOJI_PATTERN.sub("", title)
	title = re.sub(r"\s+", " ", title).strip(" .,:;!?—-")
	title = re.sub(r"^(?:пожалуйста\s+|подробно\s+)+", "", title, flags=re.IGNORECASE)
	how_to_patterns = {
		"установить": "Установка", "настроить": "Настройка", "исправить": "Исправление",
		"удалить": "Удаление", "добавить": "Добавление", "запустить": "Запуск",
		"подключить": "Подключение", "обновить": "Обновление",
	}
	for verb, noun in how_to_patterns.items():
		match = re.match(rf"^как\s+(?:мне\s+)?{verb}\s+(.+)$", title, flags=re.IGNORECASE)
		if match:
			title = f"{noun} {match.group(1)}"
			break
	else:
		title = re.sub(
			r"^(?:(?:пожалуйста\s+)?(?:напиши|создай|сделай|подготовь|сгенерируй|покажи|проверь)\s+(?:мне\s+)?|(?:расскажи|объясни)\s+(?:мне\s+)?(?:про|о|об)?\s*)",
			"",
			title,
			flags=re.IGNORECASE,
		)
	title = re.sub(r"^простеньк(?:ий|ая|ое|ие)\b", "Простой", title, flags=re.IGNORECASE)
	for accusative, nominative in {
		"архитектуру": "Архитектура", "настройку": "Настройка", "разработку": "Разработка",
		"реализацию": "Реализация", "установку": "Установка", "интеграцию": "Интеграция",
	}.items():
		title = re.sub(rf"^{accusative}\b", nominative, title, flags=re.IGNORECASE)
	title = re.sub(r"\bnode\s*\.?\s*js\b", "Node.js", title, flags=re.IGNORECASE)
	title = re.sub(r"\bjavascript\b", "JavaScript", title, flags=re.IGNORECASE)
	title = re.sub(r"\btypescript\b", "TypeScript", title, flags=re.IGNORECASE)
	title = re.sub(r"\s+", " ", title).strip(" .,:;!?—-")
	words = title.split()
	title = " ".join(words[:5]).rstrip(" ,;:-")
	title = re.sub(r"\s+(?:и|или|а|но)$", "", title, flags=re.IGNORECASE)
	if len(title) > 48:
		title = title[:48].rsplit(" ", 1)[0] or title[:48]
	if title:
		title = title[0].upper() + title[1:]
	return title or "Новый чат"


def attachment_payload(attachment: Attachment) -> dict:
	return {
		"id": attachment.id,
		"name": attachment.name,
		"size": attachment.size,
		"type": attachment.content_type,
		"url": f"{settings.api_prefix}/attachments/{attachment.id}",
		"downloadUrl": f"{settings.api_prefix}/attachments/{attachment.id}?download=true",
		"extractionStatus": attachment.extraction_status,
		"generated": attachment.extraction_status.startswith("generated"),
		"knowledgeSaved": bool(attachment.knowledge_items),
	}


def message_payload(message: Message) -> dict:
	rating = message.ratings[0] if message.ratings else None
	knowledge_item = max(message.knowledge_items, key=lambda item: item.updated_at) if message.knowledge_items else None
	return {
		"id": message.id,
		"role": message.role,
		"content": message.content,
		"status": message.status,
		"searchMode": message.search_mode,
		"modelId": message.model_id,
		"knowledgeSources": message.knowledge_sources or [],
		"error": {
			"code": message.error_code or "UNKNOWN_ERROR",
			"requestId": message.request_id,
		} if message.status == "error" and message.error_code else None,
		"branchGroupId": message.branch_group_id,
		"replyToId": message.reply_to_id,
		"isActive": message.is_active,
		"createdAt": message.created_at.isoformat(),
		"attachments": [attachment_payload(item) for item in message.attachments],
		"rating": {
			"id": rating.id,
			"score": rating.score,
			"comment": rating.comment,
			"createdAt": rating.created_at.isoformat(),
			"updatedAt": rating.updated_at.isoformat(),
		} if rating else None,
		"knowledgeItem": {
			"id": knowledge_item.id,
			"deletedAt": knowledge_item.deleted_at.isoformat() if knowledge_item.deleted_at else None,
			"rating": knowledge_item.rating,
		} if knowledge_item else None,
	}


def owned_conversation(
	db: Session,
	conversation_id: str,
	user_id: str,
	with_messages: bool = False,
	include_deleted: bool = False,
) -> Conversation:
	statement = select(Conversation).where(Conversation.id == conversation_id, Conversation.user_id == user_id)
	if not include_deleted:
		statement = statement.where(Conversation.deleted_at.is_(None))
	if with_messages:
		statement = statement.options(
			selectinload(Conversation.messages).selectinload(Message.attachments),
			selectinload(Conversation.messages).selectinload(Message.ratings),
			selectinload(Conversation.messages).selectinload(Message.knowledge_items),
		)
	conversation = db.scalar(statement)
	if conversation is None:
		raise AppError(404, "CONVERSATION_NOT_FOUND", "Диалог не найден")
	return conversation


async def permanently_delete_conversation(db: Session, conversation: Conversation) -> None:
	attachments = list(db.scalars(
		select(Attachment).where(Attachment.conversation_id == conversation.id)
	))
	attachments_by_id = {attachment.id: attachment for attachment in attachments}
	message_ids = list(db.scalars(
		select(Message.id).where(Message.conversation_id == conversation.id)
	))
	knowledge_conditions = []
	if attachments_by_id:
		knowledge_conditions.append(KnowledgeItem.source_file_id.in_(list(attachments_by_id)))
	if message_ids:
		knowledge_conditions.append(KnowledgeItem.source_message_id.in_(message_ids))
	knowledge_items = list(db.scalars(
		select(KnowledgeItem).where(or_(*knowledge_conditions))
	)) if knowledge_conditions else []
	storage = get_file_storage()
	copied_knowledge_keys: list[str] = []
	try:
		for item in knowledge_items:
			source_attachment = attachments_by_id.get(item.source_file_id or "")
			if source_attachment is not None and not item.storage_key and not item.storage_path:
				try:
					content = (
						await storage.get(source_attachment.storage_key)
						if source_attachment.storage_key
						else await asyncio.to_thread(Path(source_attachment.storage_path).read_bytes)
					)
				except (FileNotFoundError, OSError) as error:
					raise AppError(
						409,
						"KNOWLEDGE_FILE_DETACH_FAILED",
						"Не удалось безопасно отделить файл базы знаний от удаляемого чата",
					) from error
				storage_key = build_storage_key(item.user_id, "knowledge", item.id)
				await storage.save(storage_key, content, source_attachment.content_type)
				copied_knowledge_keys.append(storage_key)
				item.storage_key = storage_key
			if item.source_file_id in attachments_by_id:
				item.source_file_id = None
			if item.source_message_id in message_ids:
				item.source_message_id = None

		db.delete(conversation)
		db.commit()
	except Exception:
		db.rollback()
		for storage_key in copied_knowledge_keys:
			with suppress(Exception):
				await compensate([(storage, storage_key)])
		raise

	for attachment in attachments:
		try:
			if attachment.storage_key:
				await compensate([(storage, attachment.storage_key)])
			elif attachment.storage_path:
				await asyncio.to_thread(Path(attachment.storage_path).unlink, missing_ok=True)
		except Exception:
			logger.exception("Conversation attachment cleanup failed: attachment_id=%s", attachment.id)
