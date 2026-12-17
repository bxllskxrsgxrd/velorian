from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.core.models import Project, utc_now


def owned_project(db: Session, project_id: str, user_id: str, *, active: bool = False, lock: bool = False) -> Project:
	query = select(Project).where(Project.id == project_id, Project.user_id == user_id)
	if lock:
		query = query.with_for_update()
	project = db.scalar(query)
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
		return project, False
	project.name = name
	project.updated_at = utc_now()
	db.commit()
	return project, True


def set_project_archived(db: Session, project_id: str, user_id: str, *, archived: bool) -> tuple[Project, bool]:
	project = owned_project(db, project_id, user_id, lock=True)
	if (project.archived_at is not None) == archived:
		return project, False
	now = utc_now()
	project.archived_at = now if archived else None
	project.updated_at = now
	db.commit()
	return project, True
