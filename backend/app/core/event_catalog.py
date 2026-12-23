"""The reviewed event vocabulary. No discovery from payloads, exception text or user input."""
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal, Mapping

Category = Literal["user", "agent", "security", "system"]
Guarantee = Literal["critical_audit", "operational", "best_effort"]
Actor = Literal["user", "agent", "system", "operator", "anonymous"]


@dataclass(frozen=True)
class FieldRule:
    kind: str
    values: frozenset[str] = frozenset()
    required: bool = False
    maximum: int = 1_000_000_000_000


def choices(*values: str, required: bool = False) -> FieldRule:
    return FieldRule("enum", frozenset(values), required=required)


COUNT = FieldRule("integer")
DURATION = FieldRule("number", maximum=31_536_000_000)
PROVIDER = choices("groq", "gemini")
TASK = choices("chat", "title", "summary", "memory", "knowledge", "file_generation")
PURPOSE = choices("chat", "title", "summary", "branch_summary", "memory", "memory_extraction", "knowledge", "file_generation", "vision")
ATTEMPT = choices("full", "compact", "initial", "retry")
STAGE = choices("start", "provider_stream", "response_processing", "finalization", "post_completion",
                "persistence_exhausted", "draft", "shutdown", "cancellation", "timeout", "state_recovery")
EXCEPTION_NAMES = frozenset({
    "Exception", "RuntimeError", "ValueError", "TypeError", "KeyError", "AttributeError", "AssertionError",
    "OSError", "IOError", "PermissionError", "FileNotFoundError", "TimeoutError", "CancelledError",
    "OperationalError", "IntegrityError", "DBAPIError", "DataError", "StatementError", "ProgrammingError",
    "InterfaceError", "DisconnectionError", "PendingRollbackError", "InvalidRequestError", "StaleDataError",
    "SQLAlchemyError", "AppError", "AIPolicyError", "APIConnectionError", "APITimeoutError", "APIStatusError", "RateLimitError",
    "BadRequestError", "AuthenticationError", "PermissionDeniedError", "NotFoundError", "InternalServerError",
    "UnprocessableEntityError", "APIError", "ClientError", "ServerError", "ReadTimeout", "ConnectTimeout",
    "ConnectError", "RemoteProtocolError", "ValidationError", "JSONDecodeError", "BudgetDenied",
    "InvalidGenerationRunTransition", "AmbiguousPreferenceError",
})
EXCEPTION = FieldRule("enum", EXCEPTION_NAMES)
APP_ERROR_CODES = frozenset("""
TIMELINE_CURSOR_INVALID TIMELINE_CHANGED TIMELINE_UNAVAILABLE
OBSERVABILITY_FILTER_INVALID
DIAGNOSTICS_EXPORT_UNAVAILABLE
AI_EMPTY_RESPONSE AI_FIRST_CHUNK_TIMEOUT AI_GENERATION_LIMIT AI_GENERATION_TIMEOUT AI_MODEL_INVALID
AI_MODEL_UNAVAILABLE AI_RESPONSE_TOO_LARGE AI_SERVICE_ERROR AI_STREAM_IDLE_TIMEOUT AI_USER_GENERATION_LIMIT
ATTACHMENTS_TOTAL_SIZE_LIMIT_EXCEEDED ATTACHMENT_COUNT_LIMIT_EXCEEDED ATTACHMENT_MISSING ATTACHMENT_NOT_FOUND
AUTH_REQUIRED BRANCH_SUMMARY_UNAVAILABLE CONTEXT_TOO_LARGE CONVERSATION_DELETED CONVERSATION_NOT_DELETED
CONVERSATION_NOT_EMPTY CONVERSATION_NOT_FOUND CSRF_INVALID DOCX_COMPLEXITY_LIMIT_EXCEEDED EMAIL_EXISTS
EMPTY_ASSISTANT_RESPONSE EMPTY_KNOWLEDGE_FILE EMPTY_MESSAGE EMPTY_TITLE EXTRACTED_TEXT_LIMIT_EXCEEDED
FILE_PROCESSING_BUSY FILE_PROCESSING_FAILED FILE_PROCESSING_TIMEOUT FILE_SIZE_LIMIT_EXCEEDED
FILE_STORAGE_UNAVAILABLE GENERATION_ALREADY_ACTIVE GENERATION_BRANCH_INACTIVE GENERATION_IDEMPOTENCY_CONFLICT
GENERATION_NOT_FOUND GENERATION_STATE_INVALID GENERATION_TARGET_MISSING IMAGE_FRAMES_UNSUPPORTED
IMAGE_TOO_LARGE INSUFFICIENT_ROLE INVALID_APPROACH_EXAMPLES INVALID_APPROACH_NAME INVALID_CREDENTIALS
INVALID_CURSOR INVALID_EMAIL INVALID_MESSAGE_ACTION INVALID_PROJECT_FILTER INVALID_SESSION
KNOWLEDGE_APPROACH_EXISTS KNOWLEDGE_APPROACH_NOT_FOUND KNOWLEDGE_CURRENT_FILE_MISSING KNOWLEDGE_FILE_DELETE_FAILED
KNOWLEDGE_FILE_DETACH_FAILED KNOWLEDGE_NOT_DELETED KNOWLEDGE_NOT_FOUND KNOWLEDGE_SOURCE_EXISTS
KNOWLEDGE_SOURCE_INVALID LOGIN_EXISTS MESSAGE_NOT_FOUND MESSAGE_NOT_READY MESSAGE_TOO_LARGE OCR_TIMEOUT
OWNER_ROLE_IMMUTABLE PDF_PAGE_LIMIT_EXCEEDED PROJECT_ARCHIVED PROJECT_BUSY PROJECT_NOT_EMPTY PROJECT_NOT_FOUND
RATE_LIMITED RATING_TOO_LOW REGISTRATION_DISABLED SELF_ROLE_CHANGE_FORBIDDEN STORAGE_OBJECT_TOO_LARGE
STORAGE_REFERENCE_BUSY UNSUPPORTED_FILE_TYPE USER_NOT_FOUND AI_TIMEOUT AI_ERROR AI_BUDGET_EXCEEDED
AI_PRICING_UNAVAILABLE AI_BUDGET_UNAVAILABLE AI_PAID_CALLS_DISABLED AI_RECOVERY_HOLD
AI_APP_BUDGET_EXHAUSTED AI_USER_BUDGET_EXHAUSTED AI_BUDGET_HISTORY_UNKNOWN AI_ATTEMPT_ALREADY_CLAIMED
AI_BUDGET_CONFIGURATION_INVALID AI_BUDGET_IDENTITY_REQUIRED
AI_RATE_LIMITED AI_UNAVAILABLE AI_AUTH_ERROR AI_BAD_REQUEST SECURITY_AUDIT_UNAVAILABLE
""".split())
PROVIDER_ERROR_CODES = frozenset({"rate_limit_exceeded", "tokens", "context_length_exceeded", "invalid_api_key",
    "invalid_request_error", "model_not_found", "insufficient_quota", "permission_denied", "server_error"})


@dataclass(frozen=True)
class EventSpec:
    event_type: str
    category: Category
    levels: frozenset[str]
    statuses: frozenset[str]
    metadata: Mapping[str, FieldRule]
    guarantee: Guarantee
    destination: str
    error_codes: frozenset[str] = frozenset()
    actor_type: Actor = "system"
    schema_version: Literal[1] = 1


_specs: dict[str, EventSpec] = {}


def _register(name: str, category: Category, levels: str, *, fields: Mapping[str, FieldRule] | None = None,
              statuses: frozenset[str] = frozenset(), errors: frozenset[str] = frozenset(),
              guarantee: Guarantee = "best_effort", destination: str = "technical_jsonl",
              actor: Actor = "system") -> None:
    if name in _specs:
        raise ValueError("duplicate event registration")
    _specs[name] = EventSpec(name, category, frozenset(levels.split()), statuses,
        MappingProxyType(dict(fields or {})), guarantee, destination, errors, actor)


HTTP_STATUSES = frozenset(str(n) for n in range(100, 600))
AI_STATUSES = frozenset({"success", "error", "cancelled"})
RUN_STATUSES = frozenset({"queued", "running", "completed", "stopped", "interrupted", "failed", "error"})
RUNTIME_LOGGERS = frozenset({"velorian.observability", "velorian", "uvicorn", "uvicorn.error", "uvicorn.access",
    "sqlalchemy.engine", "sqlalchemy.engine.Engine", "httpx", "httpcore", "groq", "runtime"})
AI_FIELDS = {"provider": PROVIDER, "model": FieldRule("model"), "purpose": PURPOSE}
TOKENS = {name: COUNT for name in ("input_tokens", "output_tokens", "cached_tokens", "total_tokens")}
FAULT = {"error_stage": STAGE, "exception_type": EXCEPTION, "db_driver_code": FieldRule("db_code")}
PROGRESS = {"partial_chars": COUNT, "save_attempt": COUNT, "latency_ms": DURATION}

_register("RUNTIME_LOG", "system", "DEBUG INFO WARNING ERROR CRITICAL",
          fields={"logger": FieldRule("enum", RUNTIME_LOGGERS), "exception_type": EXCEPTION})

for _name in ("APPLICATION_READY", "APPLICATION_SHUTDOWN"):
    _register(_name, "system", "INFO")
_register("HTTP_REQUEST", "system", "INFO ERROR", statuses=HTTP_STATUSES,
          fields={"endpoint": FieldRule("endpoint"), "latency_ms": DURATION})
_register("APPLICATION_ERROR", "system", "WARNING ERROR", statuses=HTTP_STATUSES,
          fields={"endpoint": FieldRule("endpoint")}, errors=APP_ERROR_CODES)
_register("UNHANDLED_REQUEST_ERROR", "system", "ERROR", statuses=frozenset({"error"}),
          fields={"endpoint": FieldRule("endpoint")}, errors=EXCEPTION_NAMES)
_register("AI_USAGE", "agent", "INFO WARNING", statuses=AI_STATUSES, guarantee="operational",
          destination="ai_usage_source_of_truth_and_technical_projection", actor="agent",
          fields={**AI_FIELDS, **TOKENS, "task_type": TASK, "prompt_version": FieldRule("prompt_version"), "latency_ms": DURATION})
_register("AI_USAGE_PERSIST_FAILED", "system", "ERROR", statuses=frozenset({"error"}),
          fields=AI_FIELDS, errors=EXCEPTION_NAMES)
_register("ACTIVITY_EVENT_PERSIST_FAILED", "system", "ERROR", statuses=frozenset({"error"}), errors=EXCEPTION_NAMES)
_register("GROQ_API_ERROR", "agent", "ERROR", statuses=HTTP_STATUSES | {"error"}, actor="agent",
          fields={**AI_FIELDS, "latency_ms": DURATION, "task_type": TASK, "attempt": ATTEMPT,
                  "error_stage": STAGE, "exception_type": EXCEPTION}, errors=PROVIDER_ERROR_CODES | EXCEPTION_NAMES)
_register("AI_FINAL_CONTEXT", "agent", "INFO", statuses=frozenset({"prepared"}), actor="agent",
          fields={**AI_FIELDS, "task_type": TASK, "attempt": ATTEMPT, "output_limit": COUNT, "message_count": COUNT,
                  **{name: COUNT for name in ("system_tokens", "summary_tokens", "memory_tokens", "history_tokens", "user_tokens", "input_tokens")}})
_CALL_TIMES = {key:DURATION for key in ('admission_ms','ttft_ms','provider_elapsed_ms','call_elapsed_ms')}
_CALL_FIELDS = {**AI_FIELDS,**_CALL_TIMES,'attempt':ATTEMPT,'retry_index':COUNT,
    'dispatch_state':choices('not_started','unconfirmed','confirmed'),
    'evidence':choices('http_response','sdk_chunk','sdk_result','error_response'),
    'budget_mode':choices('enforced','isolated','unknown'),
    'reserved_units':FieldRule('integer',maximum=9_000_000_000_000_000_000)}
for _call_event in ('AI_ADMISSION_DECISION','AI_CALL_STARTED','AI_PROVIDER_INTERACTION_CONFIRMED','AI_FIRST_CONTENT'):
    _register(_call_event,'agent','INFO WARNING ERROR',statuses=frozenset({'granted','denied','started','success','error','cancelled'}),
        actor='agent',fields=_CALL_FIELDS,errors=APP_ERROR_CODES)
_register("AI_PROVIDER_ATTEMPT_FINISHED", "agent", "INFO WARNING ERROR", statuses=AI_STATUSES, actor="agent", errors=APP_ERROR_CODES,
          fields={**_CALL_FIELDS, **TOKENS, "task_type": TASK, "attempt": ATTEMPT, "output_limit": COUNT,
                  "latency_ms": DURATION, "exception_type": EXCEPTION,
                  "finish_reason": choices("stop", "output_limit", "safety", "tool_call", "other", "unknown"),
                  "finish_reason_raw": choices("stop", "length", "content_filter", "tool_calls", "function_call",
                      "STOP", "MAX_TOKENS", "CONTINUATION", "SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII",
                      "IMAGE_SAFETY", "IMAGE_PROHIBITED_CONTENT", "IMAGE_RECITATION", "MALFORMED_FUNCTION_CALL",
                      "UNEXPECTED_TOOL_CALL", "TOO_MANY_TOOL_CALLS", "OTHER", "LANGUAGE", "NO_IMAGE", "IMAGE_OTHER",
                      "MALFORMED_RESPONSE", "FINISH_REASON_UNSPECIFIED"),
                  "prompt_block_reason": choices("safety", "other"),
                  "prompt_block_reason_raw": choices("SAFETY", "BLOCKLIST", "PROHIBITED_CONTENT", "IMAGE_SAFETY", "MODEL_ARMOR", "JAILBREAK", "OTHER")})
_MONEY = FieldRule('integer',maximum=9_000_000_000_000_000_000)
_register('AI_BUDGET_FINALIZATION','agent','INFO WARNING ERROR',statuses=AI_STATUSES,actor='agent',errors=APP_ERROR_CODES,
    fields={**AI_FIELDS,'actual_units':_MONEY,'reserved_units':_MONEY,'cost_state':choices('known','unknown'),
        'commit_ack':choices('confirmed','unconfirmed')})
_register("AI_BUDGET_RESERVATION_EXCEEDED", "system", "WARNING",fields={'actual_units':_MONEY,'reserved_units':_MONEY})
_register('AI_USAGE_RECORDED','agent','INFO WARNING ERROR',statuses=AI_STATUSES,actor='agent',fields={**AI_FIELDS,**TOKENS,
    'task_type':TASK,'cost_state':choices('known','unknown'),'usage_state':choices('known','partial','unknown'),'cost_units':_MONEY})
_register('GENERATION_STATE_CHANGED','agent','INFO WARNING ERROR',statuses=RUN_STATUSES,actor='agent',errors=APP_ERROR_CODES,
    fields={'previous_status':choices('queued','running','completed','failed','stopped','interrupted'),
        'run_elapsed_ms':DURATION,'recovery':choices('none','orphan')})
_register('GENERATION_ADMISSION','agent','INFO WARNING ERROR',statuses=frozenset({'granted','denied'}),actor='agent',errors=APP_ERROR_CODES,
    fields={'admission_ms':DURATION})
_register("BRANCH_SUMMARY_METRICS", "agent", "INFO WARNING", statuses=AI_STATUSES, actor="agent",
          fields={**AI_FIELDS, **TOKENS, "phase": choices("generation", "persistence"),
                  "result": choices("accepted", "persisted", "error", "provider_error", "cancelled", "input_too_large", "persistence_error",
                      "discarded_length", "discarded_empty", "discarded_protected_facts", "protected_facts_overflow", "protected_facts_invalid")})

for _name, _levels in {"GENERATION_STARTED": "INFO", "GENERATION_COMPLETED": "INFO", "GENERATION_STOPPED": "INFO",
        "GENERATION_INTERRUPTED": "WARNING", "GENERATION_ORPHAN_RECOVERED": "WARNING"}.items():
    _register(_name, "agent", _levels, statuses=RUN_STATUSES, actor="agent",
              fields={**AI_FIELDS, "latency_ms": DURATION, "error_stage": STAGE})
_FAILURE_RULES = {**AI_FIELDS, **FAULT, **PROGRESS, "provider_status": FieldRule("http_status"),
                  "result": choices("transaction_outcome_unconfirmed")}
_FAILURE_FIELDS = {
    "GENERATION_FINALIZATION_WRITE_ERROR": "error_stage exception_type db_driver_code save_attempt partial_chars latency_ms result",
    "GENERATION_FINALIZATION_RECOVERED": "error_stage save_attempt",
    "GENERATION_FINALIZATION_FAILED": "error_stage exception_type db_driver_code save_attempt partial_chars latency_ms provider model purpose provider_status",
    "GENERATION_DRAFT_SAVE_FAILED": "provider model error_stage exception_type db_driver_code save_attempt partial_chars latency_ms",
    "GENERATION_PERSISTENCE_EXHAUSTED": "provider model error_stage exception_type db_driver_code",
    "GENERATION_CANCELLED": "provider model error_stage partial_chars latency_ms",
    "GENERATION_PRIMARY_ERROR": "provider model error_stage exception_type partial_chars latency_ms",
    "GENERATION_START_FAILED": "error_stage exception_type db_driver_code partial_chars provider model purpose provider_status latency_ms",
    "GENERATION_TIMEOUT": "provider model purpose provider_status latency_ms error_stage exception_type db_driver_code partial_chars",
    "GENERATION_FAILED": "provider model latency_ms",
    "AI_REQUEST_FAILED": "provider model purpose provider_status latency_ms error_stage exception_type db_driver_code partial_chars",
    "GENERATION_RESPONSE_PROCESSING_FAILED": "provider model purpose provider_status latency_ms error_stage exception_type db_driver_code partial_chars",
    "GENERATION_POST_COMPLETION_FAILED": "provider model purpose provider_status latency_ms error_stage exception_type db_driver_code partial_chars",
    "GENERATION_ORPHAN_RECOVERY_FAILED": "provider model error_stage exception_type db_driver_code",
}
for _name, _levels in {
    "GENERATION_FINALIZATION_WRITE_ERROR": "WARNING", "GENERATION_FINALIZATION_RECOVERED": "INFO",
    "GENERATION_FINALIZATION_FAILED": "ERROR", "GENERATION_DRAFT_SAVE_FAILED": "WARNING",
    "GENERATION_PERSISTENCE_EXHAUSTED": "ERROR", "GENERATION_CANCELLED": "WARNING",
    "GENERATION_PRIMARY_ERROR": "WARNING", "GENERATION_START_FAILED": "ERROR",
    "GENERATION_TIMEOUT": "WARNING", "GENERATION_FAILED": "WARNING ERROR", "AI_REQUEST_FAILED": "ERROR",
    "GENERATION_RESPONSE_PROCESSING_FAILED": "ERROR", "GENERATION_POST_COMPLETION_FAILED": "ERROR",
    "GENERATION_ORPHAN_RECOVERY_FAILED": "ERROR",
}.items():
    _register(_name, "agent", _levels, statuses=RUN_STATUSES, actor="agent",
              fields={key: _FAILURE_RULES[key] for key in _FAILURE_FIELDS[_name].split()},
              errors=APP_ERROR_CODES | EXCEPTION_NAMES)
for _name in ("GENERATION_STREAM_CLOSE_FAILED", "GROQ_STREAM_CLOSE_FAILED"):
    _register(_name, "agent", "WARNING", actor="agent", fields={"exception_type": EXCEPTION})
_SUB = {"subscription_type": choices("initial", "reconnect")}
_register("GENERATION_SUBSCRIPTION_OPENED", "agent", "INFO", fields=_SUB, actor="agent")
_register("GENERATION_SNAPSHOT_SENT", "agent", "INFO", fields=_SUB, statuses=RUN_STATUSES, actor="agent")
_register("GENERATION_SUBSCRIPTION_CLOSED", "agent", "INFO", actor="agent",
          fields={**_SUB, "close_reason": choices("unknown", "task_ended", "connection_closed", "terminal_error", "terminal_done", "terminal_snapshot")})
_register("GENERATION_SUBSCRIPTION_TERMINAL_ERROR", "agent", "WARNING", fields=_SUB, errors=APP_ERROR_CODES, actor="agent")
_register("GENERATION_RECONNECT_FAILED", "agent", "ERROR", fields={**_SUB, **FAULT}, actor="agent")
for _name, _stage in (("GENERATION_TASK_MISSING", "state_recovery"), ("GENERATION_SHUTDOWN_REQUESTED", "shutdown")):
    _register(_name, "agent", "WARNING", fields={"error_stage": choices(_stage), "partial_chars": COUNT}, actor="agent")
_register("GENERATION_SUBSCRIBER_OVERFLOW", "agent", "WARNING", fields={"partial_chars": COUNT}, actor="agent")
_register("MEMORY_JOB_SKIPPED", "agent", "WARNING", actor="agent", fields={"result": choices("shutdown", "queue_full", "not_extractable", "duplicate")})
_register("MEMORY_JOB_CANCELLED", "agent", "WARNING", actor="agent", fields={"result": choices("cancelled")})
_register("MEMORY_JOB_FAILED", "agent", "WARNING", actor="agent", fields={"exception_type": EXCEPTION})
_register("STORAGE_COMPENSATION_RETAINED", "system", "INFO WARNING", fields={"exception_type": EXCEPTION,
          "result": choices("active_reference_writer", "verification_unavailable", "persisted_reference")})
_register("STORAGE_COMPENSATION_FAILED", "system", "WARNING", fields={"exception_type": EXCEPTION,
          "result": choices("object_retained_or_unknown")})

# Registration alone does not add SQL writes or change existing profile/admin projections.
_AGENT_COUNTS = 'candidate_count selected_count excluded_count filtered_count overridden_count ranked_count deduplicated_count limit global_count project_count unassigned_count proposed_count applied_count stale_count unknown_write_count ambiguous_count extraction_attempt_count queue_depth message_count before_count after_count summary_count memory_count document_truncated_count entity_count identifier_count measurement_count'.split()
_AGENT_ESTIMATES = ['estimated_'+name+'_tokens' for name in ('system','summary','history','memory','document','knowledge','user','input')]
_AGENT_FIELDS = {name:COUNT for name in [*_AGENT_COUNTS,*_AGENT_ESTIMATES,'context_budget','max_input_budget','history_budget','effective_history_budget','context_attached_count']}
_AGENT_FIELDS.update(attempt=ATTEMPT,source=choices('knowledge','documents'),mode=choices('search','list'),
    reason=choices('none','history_budget','context_budget','input_budget','empty_query','no_candidates','no_overlap','limit',
        'not_extractable','duplicate','shutdown','queue_full','source_unconfirmed','claim_unconfirmed','claim_not_acquired',
        'legacy_history_unknown','provider_unavailable','extraction_failed','extraction_failed_or_invalid','empty_patch','persisted','persistence_unconfirmed',
        'provider_context_rejected','approach_not_found','no_active_items_for_approach','no_active_items_for_filters',
        'no_active_items','metadata_scope_only','approach_scope_only','no_meaningful_search_terms','matched','no_textual_overlap','listed'),
    result=choices('valid','invalid','empty','included','excluded'))
for _name in ('CONTEXT_BUILD_STARTED','CONTEXT_BUILD_FINISHED','CONTEXT_PROTECTED_FACTS','CONTEXT_COMPACT_RETRY',
    'MEMORY_RETRIEVAL_STARTED','MEMORY_RETRIEVAL_FINISHED','MEMORY_JOB_QUEUED',
    'MEMORY_EXTRACTION_STARTED','MEMORY_EXTRACTION_FINISHED','MEMORY_EXTRACTION_SKIPPED',
    'MEMORY_PATCH_VALIDATED','MEMORY_PATCH_SAVED','RAG_RETRIEVAL_STARTED','RAG_RETRIEVAL_FINISHED',
    'KNOWLEDGE_RETRIEVAL','KNOWLEDGE_RETRIEVAL_EMPTY'):
    _register(_name,'agent','INFO WARNING ERROR',statuses=frozenset({'started','success','error','cancelled','skipped'}),
        actor='agent',fields=_AGENT_FIELDS,errors=APP_ERROR_CODES|{'INTERNAL_ERROR'})

for _name in ("auth.registered", "auth.login", "auth.logout", "conversation.created", "conversation.deleted",
              "conversation.restored", "knowledge.created", "knowledge.deleted", "knowledge.file_uploaded",
              "knowledge.restored", "knowledge.saved_from_message", "file.uploaded", "file.generated",
              "project.created", "project.renamed", "project.archived", "project.restored", "project.deleted",
              "conversation.renamed", "conversation.project_changed", "conversation.purged",
              "message.sent", "message.edited", "message.retried", "message.rated", "message.rating_deleted",
              "generation.stopped", "knowledge.updated", "knowledge.file_replaced", "knowledge.purged",
              "approach.created", "approach.updated", "approach.deleted", "approach.archived"):
    _register(_name, "user", "INFO", statuses=frozenset({"success", "error"}), actor="user", destination="activity_store")
_register("admin.role_changed", "security", "INFO", statuses=frozenset({"success"}), actor="user",
          fields={"old_role": choices("user", "admin", "owner", required=True),
                  "new_role": choices("user", "admin", "owner", required=True)},
          guarantee="critical_audit", destination="transactional_role_change_audit")

# Durable security facts have a separate destination; legacy Activity specs are unchanged.
LEGACY_SECURITY_TYPES = frozenset({"security.authentication", "security.account_created", "security.session_ended",
    "security.access_denied", "security.csrf_rejected", "security.owner_assigned", "security.account_purged"})
EXPORT_PREPARED = 'security.diagnostics_export_prepared'
SECURITY_TYPES = LEGACY_SECURITY_TYPES | {EXPORT_PREPARED}
for _name in sorted(LEGACY_SECURITY_TYPES):
    _register(_name, "security", "INFO WARNING", statuses=frozenset({"success", "denied"}),
        actor="anonymous", fields={"source": choices("http", "cli")}, errors=APP_ERROR_CODES,
        guarantee="critical_audit", destination="security_audit_store")

_register(EXPORT_PREPARED, 'security', 'INFO', statuses=frozenset({'success'}), actor='user',
    fields={'source': choices('http', required=True), 'result': choices('prepared', required=True),
            'resource_type': choices('generation_run', required=True),
            'export_bytes': FieldRule('integer', required=True, maximum=512 * 1024)},
    guarantee='critical_audit', destination='security_audit_store')

EVENT_REGISTRY: Mapping[str, EventSpec] = MappingProxyType(_specs)
