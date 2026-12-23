"""Read-only diagnostic views over synthetic persisted facts and bounded log windows."""
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.core.database import SessionLocal
from app.core.event_catalog import EVENT_REGISTRY
from app.core.event_contracts import build_event, serialize_event
from app.core.models import AIUsageEvent, ActivityEvent, GenerationRun, GenerationRunStatus, User
from test_independent_generations import _seed_generation


def _admin(client, user_id):
    with SessionLocal() as db:
        db.get(User, user_id).role = "admin"
        db.commit()


def test_timeline_endpoint_is_available_only_to_admin(authenticated_client):
    ids = _seed_generation(authenticated_client)
    url = f"/api/admin/generation-runs/{ids['run_id']}/timeline"
    assert authenticated_client.get(url).status_code == 403
    _admin(authenticated_client, ids["user_id"])
    response = authenticated_client.get(url)
    assert response.status_code == 200 and response.json()["run"]["id"] == ids["run_id"]


@pytest.fixture
def timeline(authenticated_client, monkeypatch, tmp_path):
    from app.generation import timeline_service as service
    ids = _seed_generation(authenticated_client)
    _admin(authenticated_client, ids["user_id"])
    root, request, instance = (str(uuid4()) for _ in range(3))
    now = datetime.now(timezone.utc) - timedelta(minutes=2)
    with SessionLocal() as db:
        run = db.get(GenerationRun, ids["run_id"])
        run.diagnostic_correlation_id, run.origin_request_id, run.origin_instance_id = root, request, instance
        run.status = GenerationRunStatus.COMPLETED
        run.finished_at = now
        db.commit()
    path = tmp_path / "synthetic.jsonl"
    monkeypatch.setattr(service, "settings", replace(service.settings, observability_log_path=path, observability_log_backup_count=1))
    def event(kind="GENERATION_STARTED", *, linked=True, **fields):
        spec = EVENT_REGISTRY[kind]
        level = next(level for level in ("INFO", "WARNING", "ERROR") if level in spec.levels)
        return build_event(kind, level=level, **{
            "user_id": ids["user_id"], "conversation_id": ids["conversation_id"],
            "generation_run_id": ids["run_id"] if linked else None, "correlation_id": root,
            "request_id": request, "instance_id": instance, "created_at": now, **fields})
    def write(*events):
        path.write_text("".join(serialize_event(event) + "\n" for event in events), encoding="utf-8")
    url = f"/api/admin/generation-runs/{ids['run_id']}/timeline"
    return authenticated_client, ids, event, write, path, url


def test_complete_observed_run_and_usage_receipt_are_distinct_facts(timeline):
    client, ids, event, write, _, url = timeline
    context = event("CONTEXT_BUILD_STARTED", linked=False)
    started = event(parent_event_id=context.event_id, sequence=0)
    first = event("AI_FIRST_CONTENT", parent_event_id=started.event_id, sequence=1, metadata={"ttft_ms": 4})
    finished = event("GENERATION_COMPLETED", parent_event_id=first.event_id, sequence=2)
    memory = event("MEMORY_EXTRACTION_FINISHED", parent_event_id=finished.event_id, sequence=0)
    write(memory, finished, first, started, context)
    usage_id = str(uuid4())
    with SessionLocal() as db:
        db.add(AIUsageEvent(id=usage_id, user_id=ids["user_id"], conversation_id=ids["conversation_id"],
            diagnostic_correlation_id=started.correlation_id, generation_run_id=ids["run_id"], request_id=started.request_id,
            provider="groq", model="PRIVATE_UNREGISTERED_MODEL", purpose="chat", task_type="chat", prompt_version="chat:v1",
            status="success", input_tokens=12, output_tokens=3, created_at=memory.created_at, latency_ms=8))
        db.commit()
    response = client.get(url)
    assert response.status_code == 200
    data = response.json()
    events = [entry["event"] for entry in data["entries"] if entry["kind"] == "event"]
    assert [item["event_id"] for item in events] == [item.event_id for item in (context, started, first, finished, memory)]
    receipt, = [entry for entry in data["entries"] if entry["kind"] == "usage_receipt"]
    assert receipt["event"]["usage_event_id"] == usage_id
    assert receipt["event"]["metadata"]["input_tokens"] == 12
    assert receipt["event"]["instance_id"] is None and receipt["event"]["sequence"] is None
    assert data["completeness"]["state"] == "unknown"
    assert data["completeness"]["confirmed_event_loss"] is None
    assert "PRIVATE_UNREGISTERED_MODEL" not in response.text


def test_root_only_events_require_unique_server_root_and_matching_owner(timeline):
    client, ids, event, write, _, url = timeline
    good = event("CONTEXT_BUILD_STARTED", linked=False)
    direct = event()
    write(good, direct, event(user_id=str(uuid4())), event(generation_run_id=str(uuid4())),
          event("CONTEXT_BUILD_STARTED", linked=False, user_id=str(uuid4())),
          event("CONTEXT_BUILD_STARTED", linked=False, request_id=str(uuid4())), event(correlation_id=str(uuid4())))
    result = client.get(url).json()
    assert {entry["event"]["event_id"] for entry in result["entries"]} == {good.event_id, direct.event_id}
    with SessionLocal() as db:
        original = db.get(GenerationRun, ids["run_id"])
        db.add(GenerationRun(id=str(uuid4()), user_id=original.user_id, conversation_id=original.conversation_id,
            branch_anchor_message_id=original.branch_anchor_message_id, idempotency_key="timeline-collision",
            diagnostic_correlation_id=original.diagnostic_correlation_id))
        db.commit()
    result = client.get(url).json()
    assert [entry["event"]["event_id"] for entry in result["entries"]] == [direct.event_id]
    assert "ambiguous_root" in result["completeness"]["reasons"]


def test_activity_and_jsonl_deduplicate_without_exposing_legacy_resource_fields(timeline):
    client, ids, event, write, path, url = timeline
    stored = event("message.sent", status="success")
    with SessionLocal() as db:
        db.add(ActivityEvent(id=stored.event_id, user_id=ids["user_id"], event_type=stored.event_type, status="success",
            resource_type="message", resource_id="SYNTHETIC_PRIVATE_RESOURCE", created_at=stored.created_at,
            diagnostic_correlation_id=stored.correlation_id, request_id=stored.request_id,
            generation_run_id=stored.generation_run_id, diagnostic_schema_version=1, diagnostic_envelope=serialize_event(stored)))
        db.commit()
    write(stored, stored)
    with path.open("a") as file:
        file.write('{"event":"GENERATION_STARTED","run_id":"' + ids["run_id"] + '","content":"PRIVATE_LEGACY"}\n')
        file.write('{broken:SYNTHETIC_PRIVATE}\n{"unfinished":"PRIVATE_TAIL"')
    response = client.get(url)
    result = response.json()
    entry, = result["entries"]
    assert entry["sources"] == ["activity", "jsonl"]
    assert entry["event"]["event_id"] == stored.event_id
    assert "PRIVATE" not in response.text and result["sources"]["jsonl"]["invalid_records"] == 1
    assert result["completeness"]["state"] == "partial"


def test_active_historical_run_does_not_infer_root_from_legacy_header(timeline):
    client, ids, event, write, _, url = timeline
    root_only, direct = event("CONTEXT_BUILD_STARTED", linked=False), event()
    write(root_only, direct)
    with SessionLocal() as db:
        run = db.get(GenerationRun, ids["run_id"])
        run.diagnostic_correlation_id = run.origin_request_id = run.origin_instance_id = None
        run.correlation_id = root_only.correlation_id
        run.status, run.finished_at = GenerationRunStatus.RUNNING, None
        db.commit()
    data = client.get(url).json()
    assert data["run"]["diagnostic_correlation_id"] is None
    assert {entry["event"]["event_id"] for entry in data["entries"]} == {direct.event_id}
    assert {"origin_unknown", "run_active"} <= set(data["completeness"]["reasons"])
    assert data["run"]["finished_at"] is None


def test_restart_parent_edges_dominate_clock_skew_and_sequence_resets(timeline):
    client, _, event, write, _, url = timeline
    parent = event(sequence=100)
    child = event("GENERATION_INTERRUPTED", sequence=0, instance_id=str(uuid4()), request_id=str(uuid4()),
        parent_event_id=parent.event_id, created_at=parent.created_at - timedelta(seconds=5))
    write(child, parent)
    first = client.get(url).json()
    write(parent, child)
    second = client.get(url).json()
    assert [entry["event"]["event_id"] for entry in first["entries"]] == [parent.event_id, child.event_id]
    assert first["entries"] == second["entries"] and first["causal_order"]
    assert first["entries"][1]["event"]["duration_ms"] is None


def test_compact_stop_reconnect_attempts_and_background_memory_are_not_fabricated(timeline):
    client, _, event, write, _, url = timeline
    full_id, compact_id = str(uuid4()), str(uuid4())
    full = event("AI_PROVIDER_ATTEMPT_FINISHED", usage_event_id=full_id, metadata={"attempt": "full"})
    compact = event("AI_PROVIDER_ATTEMPT_FINISHED", parent_event_id=full.event_id, usage_event_id=compact_id, metadata={"attempt": "compact"})
    stop = event("GENERATION_STOPPED", parent_event_id=compact.event_id, status="stopped")
    reconnect = event("GENERATION_SUBSCRIPTION_OPENED", parent_event_id=stop.event_id,
        request_id=str(uuid4()), sequence=0, metadata={"subscription_type": "reconnect"})
    memory = event("MEMORY_EXTRACTION_FINISHED", parent_event_id=reconnect.event_id)
    write(memory, full, stop, reconnect, compact)
    entries = client.get(url).json()["entries"]
    assert [entry["event"]["event_id"] for entry in entries] == [item.event_id for item in (full, compact, stop, reconnect, memory)]
    assert {entry["event"]["usage_event_id"] for entry in entries[:2]} == {full_id, compact_id}
    assert len(entries) == 5


def test_partial_history_missing_parents_and_cycles_do_not_prove_delivery_loss(timeline):
    client, _, event, write, _, url = timeline
    missing = event(parent_event_id=str(uuid4()))
    write(missing)
    result = client.get(url).json()
    assert "missing_parent" in result["completeness"]["reasons"]
    assert result["completeness"]["confirmed_event_loss"] is None
    other = event(parent_event_id=missing.event_id)
    payload = json.loads(serialize_event(missing))
    payload["parent_event_id"] = other.event_id
    from app.core.event_contracts import parse_event
    write(other, parse_event(payload))
    result = client.get(url).json()
    assert len(result["entries"]) == 2 and not result["causal_order"]
    assert "parent_cycle" in result["completeness"]["reasons"]


def test_pagination_is_stable_and_changed_view_requires_refresh(timeline):
    client, _, event, write, _, url = timeline
    events = [event(created_at=event().created_at + timedelta(microseconds=n)) for n in range(7)]
    write(*reversed(events))
    response = client.get(url, params={"pageSize": 2}).json()
    ids = [entry["id"] for entry in response["entries"]]
    cursor = response["next_cursor"]
    while cursor:
        response = client.get(url, params={"pageSize": 2, "cursor": cursor}).json()
        ids.extend(entry["id"] for entry in response["entries"])
        cursor = response["next_cursor"]
    assert len(ids) == len(set(ids)) == 7
    initial = client.get(url, params={"pageSize": 1}).json()
    write(*events[1:])
    changed = client.get(url, params={"cursor": initial["next_cursor"]})
    assert changed.status_code == 409 and changed.json()["error"]["code"] == "TIMELINE_CHANGED"
    assert client.get(url, params={"cursor": "not_base64"}).status_code == 422


def test_unavailable_source_is_partial_and_raw_db_errors_are_private(timeline, monkeypatch):
    from app.generation import timeline_sql
    from sqlalchemy.exc import OperationalError
    client, _, event, write, path, url = timeline
    observed = event()
    write(observed)
    def failed(*_):
        raise OperationalError("PRIVATE SQL", {"password": "PRIVATE PARAM"}, RuntimeError("PRIVATE EXCEPTION"))
    monkeypatch.setattr(timeline_sql, "activity_events", failed)
    response = client.get(url)
    assert response.status_code == 200 and "PRIVATE" not in response.text
    assert response.json()["sources"]["activity"]["state"] == "unavailable"
    assert response.json()["entries"][0]["event"]["event_id"] == observed.event_id
    path.unlink()
    assert client.get(url).json()["sources"]["jsonl"]["state"] == "missing"
    monkeypatch.setattr(timeline_sql, "load_run", failed)
    response = client.get(url)
    assert response.status_code == 503 and "PRIVATE" not in response.text


def test_jsonl_window_limits_symlinks_and_partial_lines(timeline, monkeypatch):
    from app.generation import timeline_jsonl
    from app.core.observability import _event_policy
    client, _, event, write, path, url = timeline
    valid = event()
    write(valid)
    content = path.read_bytes()
    path.write_bytes(b"x" * (timeline_jsonl.MAX_FILE_BYTES * 2) + b"\n" + content)
    data = client.get(url).json()
    assert data["sources"]["jsonl"]["bytes_read"] <= timeline_jsonl.MAX_FILES * timeline_jsonl.MAX_FILE_BYTES
    assert data["sources"]["jsonl"]["truncated"] and len(data["entries"]) == 1
    secret = path.with_name("not-a-log.txt")
    secret.write_text("SYNTHETIC_SECRET")
    path.unlink(); path.symlink_to(secret)
    events, info = timeline_jsonl.read_window(path, 0, _event_policy(), lambda _: True)
    assert not events and info.state == "unavailable" and info.bytes_read == 0
    path.unlink(); write(valid)
    monkeypatch.setattr(timeline_jsonl, "MAX_LINES", 1)
    write(valid, event())
    data = client.get(url).json()
    assert data["sources"]["jsonl"]["records_read"] == 1 and data["sources"]["jsonl"]["truncated"]


def test_sql_limits_and_response_byte_cap(timeline, monkeypatch):
    from app.generation import timeline_service as service
    from app.generation import timeline_sql
    from app.core import event_catalog as catalog
    client, ids, event, write, _, url = timeline
    value = "я" * 900
    spec = catalog.EventSpec("synthetic.timeline", "agent", frozenset({"INFO"}), frozenset(),
        {"reason": catalog.choices(value)}, "best_effort", "synthetic")
    monkeypatch.setattr(catalog, "EVENT_REGISTRY", {**catalog.EVENT_REGISTRY, spec.event_type: spec})
    write(*(build_event(spec.event_type, level="INFO", user_id=ids["user_id"], generation_run_id=ids["run_id"],
        metadata={"reason": value}, created_at=event().created_at) for _ in range(10)))
    monkeypatch.setattr(service, "MAX_RESPONSE_BYTES", 8000)
    result = client.get(url, params={"pageSize": 100})
    assert len(result.content) <= 8000 and result.json()["has_more"] and result.json()["entries"]
    assert client.get(url, params={"pageSize": 101}).status_code == 422
    assert client.get(url, params={"pageSize": 0}).status_code == 422
    monkeypatch.setattr(timeline_sql, "MAX_SQL_ROWS", 3)
    with SessionLocal() as db:
        for _ in range(12):
            item = event("message.sent", status="success")
            db.add(ActivityEvent(id=item.event_id, user_id=ids["user_id"], event_type=item.event_type,
                resource_type="message", status="success", created_at=item.created_at,
                diagnostic_correlation_id=item.correlation_id, request_id=item.request_id,
                generation_run_id=item.generation_run_id, diagnostic_schema_version=1, diagnostic_envelope=serialize_event(item)))
        db.commit()
    data = client.get(url).json()
    assert data["sources"]["activity"]["truncated"] and data["sources"]["activity"]["records_read"] <= 6


def test_no_auth_and_owner_role_access(client, timeline):
    from sqlalchemy import update
    current, ids, event, write, _, url = timeline
    write(event())
    with SessionLocal() as db:
        db.execute(update(User).where(User.role == "owner").values(role="user"))
        db.get(User, ids["user_id"]).role = "owner"
        db.commit()
    try:
        assert current.get(url).status_code == 200
        assert current.get(f"/api/admin/generation-runs/{uuid4()}/timeline").status_code == 404
        assert current.get(url, params={"path": "/SYNTHETIC/PRIVATE"}).status_code == 200
    finally:
        with SessionLocal() as db:
            db.get(User, ids["user_id"]).role = "user"
            db.commit()
    current.post("/api/auth/logout")
    assert current.get(url).status_code == 401


def test_conflicting_file_copies_have_no_order_dependent_winner(timeline):
    from app.core.event_contracts import parse_event
    client, _, event, write, _, url = timeline
    first = event(sequence=0)
    payload = json.loads(serialize_event(first))
    payload["sequence"] = 1
    second = parse_event(payload)
    write(first, second)
    one = client.get(url).json()
    write(second, first)
    two = client.get(url).json()
    assert one["entries"] == two["entries"] == []
    assert "event_conflict" in one["completeness"]["reasons"]


def test_sql_is_bounded_read_only_and_sequence_is_evidence_only(timeline):
    from sqlalchemy import event as sql_event
    from app.core.database import engine
    client, ids, event, write, _, url = timeline
    first = event(sequence=7)
    child = event("GENERATION_COMPLETED", sequence=8, parent_event_id=first.event_id)
    write(child, first)
    statements = []
    def observe(_conn, _cursor, statement, params, *_):
        if statement.lstrip().upper().startswith("SELECT") and any(table in statement for table in ("activity_events", "ai_usage_events")):
            statements.append(statement)
    sql_event.listen(engine, "before_cursor_execute", observe)
    try:
        data = client.get(url).json()
    finally:
        sql_event.remove(engine, "before_cursor_execute", observe)
    assert len(statements) == 4 and all("LIMIT" in statement.upper() and "COUNT(" not in statement.upper() for statement in statements)
    assert data["entries"][1]["ordering_evidence"] == ["parent_event_id", "local_sequence"]
    with SessionLocal() as db:
        run = db.get(GenerationRun, ids["run_id"])
        assert run.status == GenerationRunStatus.COMPLETED and run.diagnostic_correlation_id == first.correlation_id
        assert not list(db.scalars(select(AIUsageEvent).where(AIUsageEvent.generation_run_id == run.id)))


def test_forged_sensitive_metadata_and_security_events_are_not_returned(timeline):
    client, _, event, write, path, url = timeline
    good = event()
    write(good, event("security.authentication", status="success", metadata={"source": "http"}))
    bad = json.loads(serialize_event(event("AI_FINAL_CONTEXT")))
    bad["metadata"] = {"model": "SYNTHETIC_PRIVATE_KEY", "messages": "PRIVATE_PROMPT",
                       "memory": "PRIVATE_MEMORY", "url": "https://example.test/?token=PRIVATE"}
    with path.open("a") as file:
        file.write(json.dumps(bad) + "\n")
    response = client.get(url)
    assert response.status_code == 200 and "PRIVATE" not in response.text
    assert [entry["event"]["event_id"] for entry in response.json()["entries"]] == [good.event_id]
    assert response.json()["sources"]["jsonl"]["invalid_records"] == 1
