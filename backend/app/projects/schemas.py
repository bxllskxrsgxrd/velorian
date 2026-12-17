import unicodedata
from datetime import datetime, timezone

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.models import Project


class ProjectNamePayload(BaseModel):
	model_config = ConfigDict(extra="forbid")

	name: str = Field(min_length=1, max_length=100)

	@field_validator("name", mode="before")
	@classmethod
	def normalize_name(cls, value: object) -> object:
		if not isinstance(value, str):
			return value
		if any(unicodedata.category(character) in {"Cc", "Zl", "Zp"} for character in value):
			raise ValueError("Project name contains a control character")
		return value.strip()


def project_payload(project: Project) -> dict:
	def utc_iso(value: datetime) -> str:
		return (value.replace(tzinfo=timezone.utc) if value.tzinfo is None else
			value.astimezone(timezone.utc)).isoformat()

	return {
		"id": project.id,
		"name": project.name,
		"createdAt": utc_iso(project.created_at),
		"updatedAt": utc_iso(project.updated_at),
		"archivedAt": utc_iso(project.archived_at) if project.archived_at else None,
	}
