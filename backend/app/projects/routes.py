from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.orm import Session

from app.auth.auth import get_current_user
from app.core.config import settings
from app.core.database import get_db
from app.core.models import User
from app.core.observability import record_activity_event
from app.projects.schemas import ProjectNamePayload, project_payload
from app.projects.service import create_project, delete_empty_project, list_owned_projects, owned_project, rename_project, set_project_archived
from app.projects import locking


router = APIRouter(prefix=f"{settings.api_prefix}/projects", tags=["projects"])


def _record_change(request: Request, user_id: str, project_id: str, event_type: str) -> None:
	record_activity_event(user_id=user_id, event_type=event_type, resource_type="project",
		resource_id=project_id, project_id=project_id, correlation_id=request.state.request_id)


@router.post("", status_code=201)
def create_project_route(request: Request, payload: ProjectNamePayload,
	user: User = Depends(get_current_user), db: Session = Depends(get_db)):
	project = create_project(db, user.id, payload.name)
	_record_change(request, user.id, project.id, "project.created")
	return {"project": project_payload(project)}


@router.get("")
def list_projects(archived: bool = False, page: int = Query(default=1, ge=1),
	page_size: int = Query(default=20, alias="pageSize", ge=1, le=100),
	user: User = Depends(get_current_user), db: Session = Depends(get_db)):
	projects, total = list_owned_projects(db, user.id, archived=archived, page=page, page_size=page_size)
	return {"projects": [project_payload(project) for project in projects], "page": page,
		"pageSize": page_size, "total": total, "totalPages": (total + page_size - 1) // page_size}


@router.get("/{project_id}")
def get_project(project_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
	return {"project": project_payload(owned_project(db, project_id, user.id))}


@router.patch("/{project_id}")
async def rename_project_route(request: Request, project_id: str, payload: ProjectNamePayload,
	user: User = Depends(get_current_user), db: Session = Depends(get_db)):
	user_id = user.id
	db.rollback()
	async with locking.project_transaction(db, user_id, project_id):
		project, changed = rename_project(db, project_id, user_id, payload.name)
	if changed:
		_record_change(request, user.id, project.id, "project.renamed")
	return {"project": project_payload(project)}


@router.post("/{project_id}/archive")
async def archive_project(request: Request, project_id: str,
	user: User = Depends(get_current_user), db: Session = Depends(get_db)):
	user_id = user.id
	db.rollback()
	async with locking.project_transaction(db, user_id, project_id):
		project, changed = set_project_archived(db, project_id, user_id, archived=True)
	if changed:
		_record_change(request, user.id, project.id, "project.archived")
	return {"project": project_payload(project)}


@router.post("/{project_id}/restore")
async def restore_project(request: Request, project_id: str,
	user: User = Depends(get_current_user), db: Session = Depends(get_db)):
	user_id = user.id
	db.rollback()
	async with locking.project_transaction(db, user_id, project_id):
		project, changed = set_project_archived(db, project_id, user_id, archived=False)
	if changed:
		_record_change(request, user.id, project.id, "project.restored")
	return {"project": project_payload(project)}


@router.delete("/{project_id}", status_code=204)
async def delete_project(request: Request, project_id: str,
	user: User = Depends(get_current_user), db: Session = Depends(get_db)):
	user_id = user.id
	db.rollback()
	async with locking.project_transaction(db, user_id, project_id):
		delete_empty_project(db, project_id, user_id)
	_record_change(request, user_id, project_id, "project.deleted")
	return Response(status_code=204)
