"""Synthetic contracts: removing validation must expose a failing privacy assertion."""
import json
import logging
from datetime import datetime, timezone
from types import MappingProxyType
from uuid import UUID, uuid4

import pytest

from app.core import observability
from app.core.event_catalog import EVENT_REGISTRY


def contract():
    from app.core import event_contracts
    return event_contracts


def test_versioned_contract_is_available():
    assert hasattr(observability, "build_event"), "LOG.1 needs the validated v1 event builder"


@pytest.mark.parametrize("name", sorted(EVENT_REGISTRY))
def test_every_registered_event_has_a_serializable_safe_minimum(name):
    c = contract()
    spec = EVENT_REGISTRY[name]
    level = next(level for level in ("INFO", "WARNING", "ERROR", "DEBUG", "CRITICAL") if level in spec.levels)
    metadata = {"old_role": "user", "new_role": "admin"} if name == "admin.role_changed" else {}
    if name == 'security.diagnostics_export_prepared':
        metadata = {'source': 'http', 'result': 'prepared', 'resource_type': 'generation_run', 'export_bytes': 512}
    payload = json.loads(c.serialize_event(c.build_event(name, level=level, metadata=metadata)))
    assert payload["event_type"] == name and payload["schema_version"] == 1
    assert payload["metadata"] == metadata


def test_envelope_server_identity_times_nulls_and_causal_links():
    c = contract()
    occurred = datetime(2026, 1, 1, tzinfo=timezone.utc)
    run, usage, parent = (str(uuid4()) for _ in range(3))
    event = c.build_event("AI_PROVIDER_ATTEMPT_FINISHED", level="INFO", status="success",
                          generation_run_id=run, usage_event_id=usage, parent_event_id=parent,
                          created_at=occurred, metadata={"attempt": "full", "input_tokens": None})
    payload = json.loads(c.serialize_event(event))
    assert UUID(payload["event_id"]).version == 4
    assert payload["schema_version"] == 1 and payload["category"] == "agent"
    assert payload["actor_type"] == "agent"
    assert payload["created_at"] == "2026-01-01T00:00:00+00:00"
    assert payload["recorded_at"] is None
    assert payload["conversation_id"] is None and payload["project_id"] is None
    assert payload["generation_run_id"] == run and payload["usage_event_id"] == usage
    assert payload["parent_event_id"] == parent and payload["metadata"]["input_tokens"] is None
    assert c.serialize_event(c.parse_event(payload)) == c.serialize_event(event)


def test_actor_owner_subject_remain_distinct():
    c = contract()
    owner, actor, subject = (str(uuid4()) for _ in range(3))
    event = c.build_event("admin.role_changed", level="INFO", actor_type="operator", user_id=owner,
                          actor_user_id=actor, subject_user_id=subject,
                          metadata={"old_role": "user", "new_role": "admin"})
    payload = json.loads(c.serialize_event(event))
    assert [payload[key] for key in ("user_id", "actor_user_id", "subject_user_id")] == [owner, actor, subject]


@pytest.mark.parametrize("changes", [
    {"event_type": "private_secret"}, {"schema_version": 2}, {"level": "DEBUG"},
    {"category": "security"}, {"actor_type": "root"}, {"status": "private-secret"},
    {"user_id": "password-secret"}, {"correlation_id": "client-header-secret"},
    {"duration_ms": float("nan")}, {"duration_ms": float("inf")}, {"duration_ms": -1},
    {"sequence": True}, {"sequence": -1}, {"created_at": "2026-01-01T00:00:00"},
    {"metadata": {"attempt": "password-secret"}}, {"metadata": {"input_tokens": True}},
    {"metadata": {"input_tokens": -1}}, {"metadata": {"input_tokens": float("inf")}},
    {"metadata": {"exception_type": "PrivateExceptionSecret"}},
    {"metadata": {"model": "gsk_fake_secret"}},
    {"metadata": {"finish_reason_raw": "private prompt"}},
    {"metadata": {"input_tokens": {"nested": ["private"]}}},
    {"metadata": {"attempt": ["full"]}}, {"metadata": {"attempt": "full\n"}},
    {"metadata": {"attempt": "full\ud800"}}, {"metadata": {"attempt": "полный"}},
    {"error_code": "sk_fake_secret"}, {"app_version": "private-secret"},
    {"unknown": "private-secret"},
])
def test_strict_contract_rejects_bad_types_values_and_unknown_fields(changes):
    c = contract()
    payload = json.loads(c.serialize_event(c.build_event("AI_PROVIDER_ATTEMPT_FINISHED", level="INFO")))
    payload.update(changes)
    with pytest.raises(c.EventValidationError) as caught:
        c.parse_event(payload)
    assert "secret" not in str(caught.value) and "private" not in str(caught.value)


@pytest.mark.parametrize("field", ["password", "api_key", "cookie", "authorization", "csrf_token", "env",
                                  "dsn", "content", "response", "document", "memory", "system_prompt",
                                  "reasoning", "exception", "headers", "url", "sql"])
def test_sensitive_metadata_cannot_be_serialized(field):
    c = contract()
    with pytest.raises(c.EventValidationError):
        c.build_event("AI_USAGE", level="INFO", metadata={field: "SYNTHETIC_PRIVATE"})


def test_required_metadata_and_per_event_allowlists():
    c = contract()
    with pytest.raises(c.EventValidationError):
        c.build_event("admin.role_changed", level="INFO", metadata={"old_role": "user"})
    with pytest.raises(c.EventValidationError):
        c.build_event("APPLICATION_READY", level="INFO", metadata={"input_tokens": 1})


@pytest.mark.parametrize("code", ["AI_RATE_LIMITED", "AI_UNAVAILABLE", "AI_AUTH_ERROR", "AI_BAD_REQUEST"])
def test_existing_provider_error_codes_survive_both_contracts(code):
    c = contract()
    legacy = c.sanitize_legacy_event("ERROR", "AI_REQUEST_FAILED", {"error_code": code})
    assert legacy["error_code"] == code
    current = c.build_event("AI_REQUEST_FAILED", level="ERROR", error_code=code)
    assert json.loads(c.serialize_event(current))["error_code"] == code


def test_verified_technical_strings_only():
    c = contract()
    policy = c.EventPolicy(models=frozenset({"synthetic-model"}), endpoints=frozenset({"/api/example/{id}"}))
    payload = json.loads(c.serialize_event(c.build_event("AI_USAGE", level="INFO",
        metadata={"model": "synthetic-model"}, policy=policy), policy=policy))
    assert payload["metadata"]["model"] == "synthetic-model"
    with pytest.raises(c.EventValidationError):
        c.build_event("HTTP_REQUEST", level="INFO", metadata={"endpoint": "/api/example?token=secret"}, policy=policy)


def test_utf8_limits_are_checked_on_final_json_without_truncating(monkeypatch):
    c = contract()
    from app.core import event_catalog as catalog
    # A registered enum may use Unicode; byte limits still apply to its JSON representation.
    value = "я" * 500
    fields = {f"part_{n}": catalog.FieldRule("enum", frozenset({value})) for n in range(8)}
    spec = catalog.EventSpec("synthetic.size", "system", frozenset({"INFO"}), frozenset(),
                             MappingProxyType(fields), "best_effort", "Synthetic byte-limit probe")
    monkeypatch.setattr(catalog, "EVENT_REGISTRY", {**catalog.EVENT_REGISTRY, spec.event_type: spec})
    accepted = c.build_event("synthetic.size", level="INFO", metadata={f"part_{n}": value for n in range(4)})
    encoded = c.serialize_event(accepted)
    assert len(json.loads(encoded)["metadata"]["part_0"]) == 500
    assert len(encoded.encode("utf-8")) < 8192
    with pytest.raises(c.EventValidationError, match="metadata_size"):
        c.build_event("synthetic.size", level="INFO", metadata={f"part_{n}": value for n in range(5)})
    # Isolate the total cap: temporarily relax only the independent metadata guard.
    monkeypatch.setattr(c, "MAX_METADATA_BYTES", 16384)
    with pytest.raises(c.EventValidationError, match="event_size"):
        c.build_event("synthetic.size", level="INFO", metadata={f"part_{n}": value for n in range(8)})


def test_no_arbitrary_object_stringification_or_deep_traversal():
    c = contract()
    class Private:
        def __str__(self):
            raise AssertionError("must not stringify application objects")
    nested = {}
    nested["attempt"] = nested
    for metadata in ({"attempt": Private()}, nested, {str(n): 1 for n in range(65)}):
        with pytest.raises(c.EventValidationError):
            c.build_event("AI_PROVIDER_ATTEMPT_FINISHED", level="INFO", metadata=metadata)
    event = c.build_event("AI_PROVIDER_ATTEMPT_FINISHED", level="INFO")
    event.metadata["attempt"] = Private()
    with pytest.raises(c.EventValidationError):
        c.serialize_event(event)


def test_missing_required_envelope_fields_and_no_fabricated_legacy_identity():
    c = contract()
    data = json.loads(c.serialize_event(c.build_event("APPLICATION_READY", level="INFO")))
    for key in ("event_id", "event_type", "schema_version", "category", "actor_type", "level", "created_at", "metadata"):
        with pytest.raises(c.EventValidationError):
            c.parse_event({k: v for k, v in data.items() if k != key})
    old = c.sanitize_legacy_event("INFO", "GENERATION_COMPLETED", {"status": "completed"})
    assert old == {"event": "GENERATION_COMPLETED", "level": "INFO", "status": "completed"}
    with pytest.raises(c.EventValidationError):
        c.parse_event(old)


@pytest.mark.parametrize("metadata", [
    {"provider": "gsk_fake_secret"}, {"purpose": "private-message"}, {"task_type": "private-message"},
    {"model": "synthetic-but-unregistered-model"}, {"prompt_version": "chat:v1?token=secret"},
    {"latency_ms": float("nan")}, {"latency_ms": True}, {"latency_ms": -1},
])
def test_legacy_boundary_also_removes_invalid_approved_field_values(metadata):
    c = contract()
    filtered = c.sanitize_legacy_event("INFO", "AI_USAGE", metadata)
    assert filtered == {"event": "AI_USAGE", "level": "INFO"}


def test_prometheus_labels_are_bounded_and_metrics_failure_does_not_hide_event(monkeypatch, caplog):
    from prometheus_client import CollectorRegistry, Counter
    registry = CollectorRegistry()
    metric = Counter("synthetic_events", "Synthetic events", ["event", "level"], registry=registry)
    monkeypatch.setattr(observability, "TECHNICAL_EVENTS", metric)
    with caplog.at_level(logging.INFO, logger="velorian.observability"):
        observability.log_technical_event("info", "APPLICATION_READY")
        observability.log_technical_event("private-secret", "APPLICATION_READY")
        observability.log_technical_event("info", "private-secret")
    samples = [sample for family in registry.collect() for sample in family.samples if sample.name.endswith("_total")]
    assert len(samples) == 1 and samples[0].labels == {"event": "APPLICATION_READY", "level": "INFO"}
    assert samples[0].value == 1
    assert "private-secret" not in caplog.text
    def fail_labels(*_args):
        raise OSError("private-metrics-secret")
    monkeypatch.setattr(metric, "labels", fail_labels)
    with caplog.at_level(logging.INFO, logger="velorian.observability"):
        observability.log_technical_event("info", "APPLICATION_SHUTDOWN")
    assert any('"event":"APPLICATION_SHUTDOWN"' in record.message for record in caplog.records)
    assert "private-metrics-secret" not in caplog.text


def test_production_logger_writes_both_formats_and_retains_safe_provider_diagnostics(tmp_path, monkeypatch):
    from dataclasses import replace
    c = contract()
    path = tmp_path / "synthetic.jsonl"
    original_settings = observability.settings
    monkeypatch.setattr(observability, "settings", replace(original_settings, app_env="production"))
    try:
        observability.configure_observability_logging(path)
        run, usage = str(uuid4()), str(uuid4())
        observability.log_technical_event("info", "AI_PROVIDER_ATTEMPT_FINISHED", run_id=run,
            usage_event_id=usage, provider="gemini", status="success", finish_reason="output_limit",
            finish_reason_raw="MAX_TOKENS", prompt_block_reason="safety", prompt_block_reason_raw="SAFETY",
            output_tokens=7, latency_ms=2, prompt="SYNTHETIC_PRIVATE")
        event = c.build_event("APPLICATION_READY", level="INFO")
        observability.structured_logger.info(c.serialize_event(event))
        for handler in observability.structured_logger.handlers:
            handler.flush()
        lines = path.read_text().splitlines()
        old, new = map(json.loads, lines)
        assert old["run_id"] == run and old["usage_event_id"] == usage
        assert old["finish_reason_raw"] == "MAX_TOKENS" and old["prompt_block_reason_raw"] == "SAFETY"
        assert old["output_tokens"] == 7 and old["latency_ms"] == 2
        assert new["event_id"] == event.event_id and new["schema_version"] == 1
        assert "SYNTHETIC_PRIVATE" not in "".join(lines)
    finally:
        monkeypatch.setattr(observability, "settings", original_settings)
        observability.configure_observability_logging()


def test_formatter_does_not_render_application_objects_or_raw_exceptions():
    formatter = observability.SafeProductionFormatter()
    class Private:
        def __str__(self):
            raise AssertionError("must not render application objects")
    record = logging.LogRecord("velorian.observability", logging.ERROR, "", 0, Private(), (), None)
    assert json.loads(formatter.format(record))["event"] == "RUNTIME_LOG"
    try:
        raise RuntimeError("SYNTHETIC_PRIVATE")
    except RuntimeError:
        import sys
        record.exc_info = sys.exc_info()
    result = formatter.format(record)
    assert json.loads(result)["exception_type"] == "RuntimeError" and "SYNTHETIC_PRIVATE" not in result


def test_guarantee_classes_do_not_replace_operational_stores():
    from app.core.event_catalog import EVENT_REGISTRY
    assert EVENT_REGISTRY["admin.role_changed"].guarantee == "critical_audit"
    assert EVENT_REGISTRY["AI_USAGE"].guarantee == "operational"
    assert EVENT_REGISTRY["GENERATION_COMPLETED"].guarantee == "best_effort"


def test_legacy_and_v1_formatter_use_same_privacy_boundary():
    c = contract()
    formatter = observability.SafeProductionFormatter()
    run = str(uuid4())
    for payload in (
        {"event": "AI_PROVIDER_ATTEMPT_FINISHED", "level": "INFO", "run_id": run,
         "finish_reason": "stop", "finish_reason_raw": "stop", "prompt": "SYNTHETIC_PRIVATE",
         "model": "SYNTHETIC_PRIVATE", "exception_type": "SYNTHETIC_PRIVATE"},
        json.loads(c.serialize_event(c.build_event("AI_PROVIDER_ATTEMPT_FINISHED", level="INFO",
            generation_run_id=run, metadata={"finish_reason": "stop"}))),
    ):
        record = logging.LogRecord("velorian.observability", logging.INFO, "", 0, json.dumps(payload), (), None)
        rendered = formatter.format(record)
        assert "SYNTHETIC_PRIVATE" not in rendered
        assert run in rendered and '"stop"' in rendered


def test_unknown_events_bad_json_and_failing_handlers_never_recurse(monkeypatch, caplog):
    formatter = observability.SafeProductionFormatter()
    for payload in ("[]", "null", "{", '{"event":"SYNTHETIC_PRIVATE"}', "[" * 10000,
                    '{"event":"AI_USAGE","metadata":{"prompt":"SYNTHETIC_PRIVATE"}}'):
        record = logging.LogRecord("velorian.observability", logging.ERROR, "", 0, payload, (), None)
        assert "SYNTHETIC_PRIVATE" not in formatter.format(record)
    class BrokenHandler(logging.Handler):
        def emit(self, record):
            raise OSError("SYNTHETIC_PRIVATE")
    handler = BrokenHandler()
    observability.structured_logger.addHandler(handler)
    try:
        observability.log_technical_event("info", "APPLICATION_READY")
        observability.log_technical_event("error", "SYNTHETIC_PRIVATE", prompt="SYNTHETIC_PRIVATE")
    finally:
        observability.structured_logger.removeHandler(handler)
    assert "SYNTHETIC_PRIVATE" not in caplog.text
