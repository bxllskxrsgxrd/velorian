import json
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

from app.providers import chat_providers
from app.main import app
from test_api import FakeGroq


BASELINE = Path(__file__).resolve().parents[2] / "docs/backend-architecture/stage-1"


def test_openapi_matches_stage_1():
	baseline = json.loads((BASELINE / "openapi.json").read_text(encoding="utf-8"))
	current = app.openapi()
	admin_additions = {"/api/admin/usage", "/api/admin/usage/users", "/api/admin/usage/events", "/api/admin/activity",
		"/api/admin/generation-runs/{run_id}/timeline", "/api/admin/generation-runs", "/api/admin/agent-activity", "/api/admin/security",
		"/api/admin/generation-runs/{run_id}/diagnostics/export"}
	project_additions = {
		"/api/projects": {"get", "post"},
		"/api/projects/{project_id}": {"get", "patch", "delete"},
		"/api/projects/{project_id}/archive": {"post"},
		"/api/projects/{project_id}/restore": {"post"},
		"/api/conversations/{conversation_id}/project": {"patch"},
	}
	additions = admin_additions | set(project_additions)
	assert set(current["paths"]) == set(baseline["paths"]) | additions
	for path, methods in project_additions.items():
		assert set(current["paths"][path]) == methods
	new_schemas = {"ProjectNamePayload", "ConversationCreatePayload", "ConversationProjectPayload"}
	new_schemas |= {"TimelineResponse", "RunSnapshot", "TimelineEntry", "EventEnvelope", "SourceInfo", "Completeness"}
	new_schemas.add("GenerationRunStatus")
	assert set(current["components"]["schemas"]) - set(baseline["components"]["schemas"]) == new_schemas
	current = deepcopy(current)
	create_schema = current["components"]["schemas"]["ConversationCreatePayload"]
	assert set(create_schema["properties"]) == {"title", "projectId"}
	assert create_schema["properties"]["title"] == baseline["components"]["schemas"]["ConversationPayload"]["properties"]["title"]
	parameters = current["paths"]["/api/conversations"]["get"]["parameters"]
	assert {parameter["name"] for parameter in parameters} - {parameter["name"] for parameter in baseline["paths"]["/api/conversations"]["get"]["parameters"]} == {"projectId", "unassigned"}
	current["paths"]["/api/conversations"]["get"]["parameters"] = [parameter for parameter in parameters if parameter["name"] not in {"projectId", "unassigned"}]
	current["paths"]["/api/conversations"]["post"]["requestBody"]["content"]["application/json"]["schema"]["$ref"] = "#/components/schemas/ConversationPayload"
	assert {**current,
		"paths": {path: value for path, value in current["paths"].items() if path not in additions},
		"components": {**current["components"], "schemas": {
			name: schema for name, schema in current["components"]["schemas"].items()
			if name not in new_schemas
		}},
	} == baseline


def test_http_examples_match_stage_1(client, monkeypatch):
	monkeypatch.setattr(chat_providers, "client", FakeGroq())
	client.headers["X-Request-ID"] = "read-baseline"
	responses = [client.get("/api/auth/me")]
	identity = f"contract-{uuid4().hex}"
	registered = client.post("/api/auth/register", json={
		"login": identity, "email": f"{identity}@example.com", "password": "strong-password",
	})
	assert registered.status_code == 200
	client.headers["X-CSRF-Token"] = registered.json()["csrfToken"]
	responses.append(client.post("/api/conversations", json={"title": "Этап 1"}))
	conversation_id = responses[-1].json()["conversation"]["id"]
	url = f"/api/conversations/{conversation_id}"
	first = client.post(
		f"{url}/stream", data={"prompt": "Поздоровайся"}, headers={"X-Request-ID": "chat-baseline"},
	)
	responses.append(first)
	events = [json.loads(line) for line in first.text.splitlines() if line]
	meta = events[0]
	run_id = meta["generationRunId"]
	assistant_id = meta["assistantMessageId"]
	responses.append(client.post(
		f"{url}/stream", data={"prompt": "Поздоровайся"}, headers={"X-Request-ID": "chat-baseline"},
	))
	responses.append(client.get(url))
	responses.append(client.get(f"{url}/generation"))
	responses.append(client.get(
		f"/api/generation-runs/{run_id}/stream",
		params={"conversation_id": conversation_id, "assistant_message_id": assistant_id},
	))
	responses.append(client.delete(url))

	identifiers = {
		conversation_id: "<conversation>",
		meta["userMessage"]["id"]: "<user-message>",
		assistant_id: "<assistant-message>",
		run_id: "<run>",
	}

	def normalize(value):
		if isinstance(value, dict):
			if "projectId" in value and "title" in value:
				assert value["projectId"] is None
				value = {key: item for key, item in value.items() if key != "projectId"}
			return {
				key: "<timestamp>" if key in {"createdAt", "updatedAt", "deletedAt"} and item is not None else normalize(item)
				for key, item in value.items()
			}
		if isinstance(value, list):
			return [normalize(item) for item in value]
		return identifiers.get(value, value) if isinstance(value, str) else value

	baseline = json.loads((BASELINE / "http-examples.json").read_text(encoding="utf-8"))
	assert len(responses) == len(baseline)
	for response, expected in zip(responses, baseline):
		assert response.status_code == expected["status"], expected["path"]
		for name, value in expected["headers"].items():
			assert response.headers.get(name) == value, (expected["path"], name)
		if not response.content:
			body = None
		elif response.headers["content-type"] == "application/x-ndjson":
			body = [json.loads(line) for line in response.text.splitlines() if line]
		else:
			body = response.json()
		assert normalize(body) == expected["body"], expected["path"]
