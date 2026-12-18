"""Project assignment checks; caller holds the generation conversation gate."""
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.core.models import Attachment, BranchSummary, Conversation, DocumentChunk, GenerationRun, Message, utc_now
from app.projects.service import owned_project
from app.chat.memory_tasks import memory_task_manager


def assign_empty_conversation(db: Session, conversation_id: str, user_id: str, project_id: str | None) -> Conversation:
	conversation = db.scalar(select(Conversation).where(
		Conversation.id == conversation_id, Conversation.user_id == user_id,
	).with_for_update().execution_options(populate_existing=True))
	if conversation is None:
		raise AppError(404, "CONVERSATION_NOT_FOUND", "Диалог не найден")
	if conversation.deleted_at is not None:
		raise AppError(409, "CONVERSATION_DELETED", "Диалог находится в корзине")
	for target in sorted({value for value in (conversation.project_id, project_id) if value is not None}):
		owned_project(db, target, user_id, active=True, lock=True)
	for model in (Message, BranchSummary, GenerationRun, Attachment, DocumentChunk):
		if db.scalar(select(model.id).where(model.conversation_id == conversation.id).limit(1)) is not None:
			raise AppError(409, "CONVERSATION_NOT_EMPTY", "Привязку можно изменить только у пустого диалога")
	if memory_task_manager.has_conversation_jobs(user_id, conversation.id):
		raise AppError(409, "CONVERSATION_NOT_EMPTY", "Для диалога выполняется обработка памяти")
	if conversation.project_id != project_id:
		conversation.project_id = project_id
		conversation.updated_at = utc_now()
	db.commit()  # Idempotent assignment must also release row locks under the gate.
	db.refresh(conversation)
	return conversation
