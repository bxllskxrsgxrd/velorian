"""Project HTTP contracts on the isolated test database."""

from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy import event, select

from app.auth.roles import UserRole
from app.core.database import SessionLocal, engine
from app.core.models import ActivityEvent, Conversation, Project, StructuredMemoryItem, User


def _register(client):
	identity = "project-" + uuid4().hex
	response = client.post("/api/auth/register", json={
		"login": identity, "email": f"{identity}@example.test", "password": "strong-password",
	})
	assert response.status_code == 200
	client.headers["X-CSRF-Token"] = response.json()["csrfToken"]
	return response.json()["user"]["id"]


def _create(client, name="Project"):
	response = client.post("/api/projects", json={"name": name})
	assert response.status_code == 201
	return response.json()["project"]


def test_create_get_and_list_allow_duplicate_names_and_plain_conversations(client):
	user_id = _register(client)
	client.headers["X-Request-ID"] = "project-contract"
	first = _create(client, "  Проект 🧪  ")
	second = _create(client, "Проект 🧪")
	assert first["id"] != second["id"]
	assert first["name"] == second["name"] == "Проект 🧪"
	assert set(first) == {"id", "name", "createdAt", "updatedAt", "archivedAt"}
	assert first["archivedAt"] is None
	assert datetime.fromisoformat(first["createdAt"]).tzinfo is not None
	get_response = client.get(f"/api/projects/{first['id']}")
	assert get_response.headers["X-Request-ID"] == "project-contract"
	assert get_response.json() == {"project": first}
	listing = client.get("/api/projects").json()
	assert listing["total"] == 2 and listing["pageSize"] == 20
	assert {item["id"] for item in listing["projects"]} == {first["id"], second["id"]}
	conversation = client.post("/api/conversations", json={"title": "Обычный чат"})
	assert conversation.status_code == 200
	with SessionLocal() as db:
		assert db.get(Conversation, conversation.json()["conversation"]["id"]).project_id is None
		assert [(project.id, project.user_id) for project in db.scalars(select(Project).where(
			Project.id.in_([first['id'], second['id']])).order_by(Project.id))] == sorted([
			(first['id'], user_id), (second['id'], user_id)])


@pytest.mark.parametrize("name,expected", [
	("X", 201), ("Я" * 100, 201), ("", 422), ("  ", 422),
	("x" * 101, 422), ("line\nbreak", 422), ("tab\tname", 422),
	("\nName\n", 422), ("\tName", 422), ("line\u2028break", 422), (1, 422),
])
def test_project_name_validation(client, name, expected):
	_register(client)
	response = client.post("/api/projects", json={"name": name})
	assert response.status_code == expected
	if expected == 422:
		assert response.json()["error"]["code"] == "VALIDATION_ERROR"


def test_rejects_extra_fields_and_owner_assignment(client):
	user_id = _register(client)
	for payload in ({"name": "Wrong", "user_id": "other"}, {"name": "Wrong", "archivedAt": None}):
		assert client.post("/api/projects", json=payload).status_code == 422
	project = _create(client)
	assert client.patch(f"/api/projects/{project['id']}", json={"name": "Wrong", "user_id": "other"}).status_code == 422
	with SessionLocal() as db:
		assert db.get(Project, project["id"]).user_id == user_id


def test_list_filters_archived_and_paginates_stably_without_related_queries(client):
	_register(client)
	projects = [_create(client, f"Project {index}") for index in range(3)]
	with SessionLocal() as db:
		for project in projects:
			row = db.get(Project, project["id"])
			row.updated_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
		db.commit()
	seen = []
	def count_project_selects(_connection, _cursor, statement, _parameters, _context, _many):
		if statement.lstrip().upper().startswith("SELECT") and "projects" in statement:
			seen.append(statement)
	event.listen(engine, "before_cursor_execute", count_project_selects)
	try:
		first = client.get("/api/projects", params={"page": 1, "pageSize": 2})
		second = client.get("/api/projects", params={"page": 2, "pageSize": 2})
	finally:
		event.remove(engine, "before_cursor_execute", count_project_selects)
	assert first.status_code == second.status_code == 200
	assert first.json()["total"] == second.json()["total"] == 3
	assert first.json()["totalPages"] == 2
	assert [p["id"] for p in first.json()["projects"] + second.json()["projects"]] == sorted(p["id"] for p in projects)[::-1]
	assert len(seen) == 4  # count and page query, independent of project count
	assert client.get("/api/projects", params={"pageSize": 101}).status_code == 422
	assert client.get("/api/projects", params={"pageSize": 100}).status_code == 200
	assert client.get("/api/projects", params={"page": 0}).status_code == 422


def test_archive_restore_are_idempotent_and_preserve_related_data(client):
	user_id = _register(client)
	project = _create(client)
	with SessionLocal() as db:
		db.add(Conversation(user_id=user_id, project_id=project["id"], title="Existing"))
		db.add(StructuredMemoryItem(user_id=user_id, scope="project", project_id=project["id"], category="preferences", name="language", value="ru"))
		db.commit()
	url = f"/api/projects/{project['id']}"
	archived = client.post(url + "/archive")
	assert archived.status_code == 200 and archived.json()["project"]["archivedAt"] is not None
	assert client.post(url + "/archive").json() == archived.json()
	assert client.patch(url, json={"name": "Forbidden"}).status_code == 409
	assert client.get(url).status_code == 200
	assert client.get("/api/projects").json()["total"] == 0
	assert client.get("/api/projects", params={"archived": "true"}).json()["total"] == 1
	restored = client.post(url + "/restore")
	assert restored.status_code == 200 and restored.json()["project"]["archivedAt"] is None
	assert client.post(url + "/restore").json() == restored.json()
	assert client.patch(url, json={"name": "Renamed"}).json()["project"]["name"] == "Renamed"
	from app.core.observability import drain_observability_writes
	client.portal.call(drain_observability_writes)
	with SessionLocal() as db:
		assert db.scalar(select(Conversation).where(Conversation.project_id == project["id"])) is not None
		assert db.scalar(select(StructuredMemoryItem).where(StructuredMemoryItem.project_id == project["id"])) is not None
		events = list(db.scalars(select(ActivityEvent.event_type).where(ActivityEvent.resource_id == project["id"])))
		assert events.count("project.created") == events.count("project.archived") == events.count("project.restored") == events.count("project.renamed") == 1


def test_auth_csrf_and_owner_scope_hide_foreign_projects(client):
	assert client.get("/api/projects").status_code == 401
	first_user = _register(client)
	project = _create(client)
	client.headers["X-CSRF-Token"] = "invalid"
	assert client.post("/api/projects", json={"name": "No CSRF"}).status_code == 403
	client.headers["X-CSRF-Token"] = client.get("/api/auth/csrf").json()["csrfToken"]
	second_user = _register(client)
	for role in (UserRole.USER, UserRole.ADMIN, UserRole.OWNER):
		with SessionLocal() as db:
			user = db.get(User, second_user)
			user.role = role
			db.commit()
		assert client.get("/api/projects").json()["total"] == 0
		client.headers["X-Request-ID"] = "project-not-found"
		missing = client.get("/api/projects/missing")
		foreign = client.get(f"/api/projects/{project['id']}")
		assert missing.status_code == foreign.status_code == 404
		assert missing.json() == foreign.json()
		assert client.patch(f"/api/projects/{project['id']}", json={"name": "No"}).status_code == 404
		assert client.post(f"/api/projects/{project['id']}/archive").status_code == 404
	assert first_user != second_user
