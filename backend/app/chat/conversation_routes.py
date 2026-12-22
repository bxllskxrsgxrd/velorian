from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, Field, ConfigDict
from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.auth.auth import get_current_user
from app.core.config import settings
from app.chat.conversations import clean_title, message_payload, owned_conversation, permanently_delete_conversation
from app.core.database import get_db
from app.core.errors import AppError
from app.core.models import Conversation, User, utc_now
from app.core.observability import record_activity_event
from app.projects.service import owned_project
from app.projects.conversations import assign_empty_conversation
from app.generation.generation_tasks import generation_task_manager
from app.projects import locking


router = APIRouter(prefix=f"{settings.api_prefix}/conversations", tags=["conversations"])


class ConversationPayload(BaseModel):
	title: str = Field(default="Новый чат", min_length=1, max_length=160)


class ConversationCreatePayload(ConversationPayload):
	project_id: str | None = Field(default=None, alias="projectId")


class ConversationProjectPayload(BaseModel):
	model_config = ConfigDict(extra="forbid")
	project_id: str | None = Field(alias="projectId")


def _conversation_payload(conversation: Conversation, include_messages: bool = False) -> dict:
	payload = {
		"id": conversation.id,
		"projectId": conversation.project_id,
		"title": conversation.title,
		"createdAt": conversation.created_at.isoformat(),
		"updatedAt": conversation.updated_at.isoformat(),
		"deletedAt": conversation.deleted_at.isoformat() if conversation.deleted_at else None,
	}
	if include_messages:
		payload["messages"] = [message_payload(message) for message in conversation.messages]
	return payload


@router.get("")
def list_conversations(project_id: str | None = Query(default=None, alias="projectId"), unassigned: bool = False,
	user: User = Depends(get_current_user), db: Session = Depends(get_db)):
	if project_id is not None and unassigned:
		raise AppError(422, "INVALID_PROJECT_FILTER", "Выберите один фильтр принадлежности")
	query = select(Conversation).where(
		Conversation.user_id == user.id,
		Conversation.deleted_at.is_(None),
	)
	if project_id is not None:
		owned_project(db, project_id, user.id)
		query = query.where(Conversation.project_id == project_id)
	elif unassigned:
		query = query.where(Conversation.project_id.is_(None))
	items = db.scalars(query.order_by(desc(Conversation.updated_at))).all()
	return {"conversations": [_conversation_payload(item) for item in items]}


@router.get("/trash")
def list_deleted_conversations(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
	items = db.scalars(select(Conversation).where(
		Conversation.user_id == user.id,
		Conversation.deleted_at.is_not(None),
	).order_by(desc(Conversation.deleted_at))).all()
	return {"conversations": [_conversation_payload(item) for item in items]}


@router.post("")
async def create_conversation(request: Request, payload: ConversationCreatePayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
	raw_title = payload.title.strip()
	if not raw_title:
		raise AppError(422, "EMPTY_TITLE", "Название диалога не может быть пустым")
	title = clean_title(raw_title)
	user_id = user.id
	db.rollback()
	async with locking.project_transaction(db, user_id, payload.project_id):
		if payload.project_id is not None:
			owned_project(db, payload.project_id, user_id, active=True, lock=True)
		conversation = Conversation(user_id=user_id, title=title, project_id=payload.project_id)
		db.add(conversation)
		db.commit()
	record_activity_event(
		user_id=user.id,
		event_type="conversation.created",
		resource_type="conversation",
		resource_id=conversation.id,
		conversation_id=conversation.id, project_id=conversation.project_id,
		correlation_id=request.state.request_id,
	)
	return {"conversation": _conversation_payload(conversation)}


@router.patch("/{conversation_id}/project")
async def assign_conversation_project(conversation_id: str, payload: ConversationProjectPayload,
	user: User = Depends(get_current_user), db: Session = Depends(get_db)):
	user_id = user.id
	db.rollback()
	async with generation_task_manager.serialize_conversation(user_id, conversation_id):
		source_project_id = db.scalar(select(Conversation.project_id).where(
			Conversation.id == conversation_id, Conversation.user_id == user_id))
		db.rollback()
		async with locking.project_transaction(db, user_id, source_project_id, payload.project_id):
			conversation = assign_empty_conversation(db, conversation_id, user_id, payload.project_id)
		if source_project_id != conversation.project_id:
			record_activity_event(user_id=user_id,event_type='conversation.project_changed',resource_type='conversation',
				resource_id=conversation.id,conversation_id=conversation.id,project_id=conversation.project_id)
		return {"conversation": _conversation_payload(conversation)}


@router.post("/trash/{conversation_id}/restore")
def restore_conversation(request: Request, conversation_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
	conversation = owned_conversation(db, conversation_id, user.id, include_deleted=True)
	if conversation.deleted_at is None:
		raise AppError(409, "CONVERSATION_NOT_DELETED", "Диалог не находится в корзине")
	conversation.deleted_at = None
	conversation.updated_at = utc_now()
	db.commit()
	record_activity_event(
		user_id=user.id,
		event_type="conversation.restored",
		resource_type="conversation",
		resource_id=conversation.id,
		conversation_id=conversation.id, project_id=conversation.project_id,
		correlation_id=request.state.request_id,
	)
	return {"conversation": _conversation_payload(conversation)}


@router.delete("/trash")
async def empty_conversation_trash(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
	conversation_ids = list(db.scalars(select(Conversation.id).where(
		Conversation.user_id == user.id,
		Conversation.deleted_at.is_not(None),
	)))
	for conversation_id in conversation_ids:
		conversation = db.get(Conversation, conversation_id)
		if conversation is not None:
			project_id = conversation.project_id
			await permanently_delete_conversation(db, conversation)
			record_activity_event(user_id=user.id,event_type='conversation.purged',resource_type='conversation',
				resource_id=conversation_id,conversation_id=conversation_id,project_id=project_id)
	return Response(status_code=204)


@router.delete("/trash/{conversation_id}")
async def permanently_delete_conversation_endpoint(
	conversation_id: str,
	user: User = Depends(get_current_user),
	db: Session = Depends(get_db),
):
	conversation = owned_conversation(db, conversation_id, user.id, include_deleted=True)
	if conversation.deleted_at is None:
		raise AppError(409, "CONVERSATION_NOT_DELETED", "Сначала переместите диалог в корзину")
	project_id = conversation.project_id
	await permanently_delete_conversation(db, conversation)
	record_activity_event(user_id=user.id,event_type='conversation.purged',resource_type='conversation',
		resource_id=conversation_id,conversation_id=conversation_id,project_id=project_id)
	return Response(status_code=204)


@router.get("/{conversation_id}")
def get_conversation(conversation_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
	conversation = owned_conversation(db, conversation_id, user.id, with_messages=True)
	conversation.messages.sort(key=lambda message: message.created_at)
	return {"conversation": _conversation_payload(conversation, include_messages=True)}


@router.patch("/{conversation_id}")
def rename_conversation(conversation_id: str, payload: ConversationPayload, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
	conversation = owned_conversation(db, conversation_id, user.id)
	raw_title = payload.title.strip()
	if not raw_title:
		raise AppError(422, "EMPTY_TITLE", "Название диалога не может быть пустым")
	title = clean_title(raw_title)
	changed = conversation.title != title
	conversation.title = title
	conversation.updated_at = utc_now()
	db.commit()
	if changed:
		record_activity_event(user_id=user.id,event_type='conversation.renamed',resource_type='conversation',
			resource_id=conversation.id,conversation_id=conversation.id,project_id=conversation.project_id)
	return {"conversation": _conversation_payload(conversation)}


@router.delete("/{conversation_id}")
def delete_conversation(request: Request, conversation_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
	conversation = owned_conversation(db, conversation_id, user.id)
	conversation.deleted_at = utc_now()
	conversation.updated_at = utc_now()
	db.commit()
	record_activity_event(
		user_id=user.id,
		event_type="conversation.deleted",
		resource_type="conversation",
		resource_id=conversation.id,
		conversation_id=conversation.id, project_id=conversation.project_id,
		correlation_id=request.state.request_id,
	)
	return Response(status_code=204)
