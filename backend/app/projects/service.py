from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.core.models import Conversation, GenerationRun, GenerationRunStatus, MemoryExtractionRun, Project, StructuredMemoryItem, utc_now
from app.chat.memory_tasks import memory_task_manager
from app.generation.generation_tasks import generation_task_manager


def owned_project(db: Session, project_id: str, user_id: str, *, active: bool = False, lock: bool = False) -> Project:
	query = select(Project).where(Project.id == project_id, Project.user_id == user_id)
	if lock:
		query = query.with_for_update()
	project = db.scalar(query.execution_options(populate_existing=True))
	if project is None:
		raise AppError(404, "PROJECT_NOT_FOUND", "Проект не найден")
	if active and project.archived_at is not None:
		raise AppError(409, "PROJECT_ARCHIVED", "Проект находится в архиве")
	return project


def list_owned_projects(db: Session, user_id: str, *, archived: bool, page: int, page_size: int) -> tuple[list[Project], int]:
	condition = Project.archived_at.is_not(None) if archived else Project.archived_at.is_(None)
	filtered = (Project.user_id == user_id, condition)
	total = db.scalar(select(func.count()).select_from(Project).where(*filtered)) or 0
	items = list(db.scalars(select(Project).where(*filtered).order_by(
		Project.updated_at.desc(), Project.id.desc(),
	).offset((page - 1) * page_size).limit(page_size)))
	return items, total


def create_project(db: Session, user_id: str, name: str) -> Project:
	project = Project(user_id=user_id, name=name)
	db.add(project)
	db.commit()
	return project


def rename_project(db: Session, project_id: str, user_id: str, name: str) -> tuple[Project, bool]:
	project = owned_project(db, project_id, user_id, active=True, lock=True)
	if project.name == name:
		db.commit()  # Release FOR UPDATE before the process gate is released.
		return project, False
	project.name = name
	project.updated_at = utc_now()
	db.commit()
	return project, True


def set_project_archived(db: Session, project_id: str, user_id: str, *, archived: bool) -> tuple[Project, bool]:
	project = owned_project(db, project_id, user_id, lock=True)
	if (project.archived_at is not None) == archived:
		db.commit()
		return project, False
	if archived:
		ensure_project_idle(db, project_id, user_id)
	now = utc_now()
	project.archived_at = now if archived else None
	project.updated_at = now
	db.commit()
	return project, True


def ensure_project_idle(db: Session, project_id: str, user_id: str) -> None:
	chats = select(Conversation.id).where(Conversation.project_id == project_id, Conversation.user_id == user_id)
	active_run = db.scalar(select(GenerationRun.id).where(GenerationRun.conversation_id.in_(chats),
		GenerationRun.status.in_([GenerationRunStatus.QUEUED, GenerationRunStatus.RUNNING])).limit(1))
	processing_memory = db.scalar(select(MemoryExtractionRun.generation_run_id).join(
		GenerationRun, GenerationRun.id == MemoryExtractionRun.generation_run_id).where(
		GenerationRun.conversation_id.in_(chats), MemoryExtractionRun.status == "processing").limit(1))
	live_run = db.scalar(select(GenerationRun.id).where(GenerationRun.conversation_id.in_(chats),
		GenerationRun.id.in_(generation_task_manager.live_run_ids())).limit(1))
	if active_run is not None or processing_memory is not None or live_run is not None or any(
		memory_task_manager.has_conversation_jobs(user_id, chat_id) or generation_task_manager.is_preparing_conversation(user_id, chat_id)
		for chat_id in db.scalars(chats)):
		raise AppError(409, "PROJECT_BUSY", "В проекте выполняется обработка данных")


def delete_empty_project(db: Session, project_id: str, user_id: str) -> None:
	project = owned_project(db, project_id, user_id, lock=True)
	for model in (Conversation, StructuredMemoryItem):
		if db.scalar(select(model.id).where(model.project_id == project_id).limit(1)) is not None:
			raise AppError(409, "PROJECT_NOT_EMPTY", "Можно удалить только пустой проект")
	db.delete(project)
	db.commit()
