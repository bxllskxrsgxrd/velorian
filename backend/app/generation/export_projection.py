"""Export-only field allowlist and per-document aliases. Never copies arbitrary trees."""
from datetime import datetime
import re

from app.core.event_catalog import APP_ERROR_CODES, PROVIDER_ERROR_CODES, EVENT_REGISTRY
from app.core.event_contracts import validate_field
from app.generation.timeline_sql import safe_value, utc, uuid_or_none

LINKS = ('event_id', 'user_id', 'actor_user_id', 'subject_user_id', 'correlation_id', 'request_id',
         'generation_run_id', 'conversation_id', 'project_id', 'usage_event_id', 'parent_event_id', 'instance_id')
TOKENS = frozenset(('input_tokens', 'output_tokens', 'cached_tokens', 'total_tokens'))
PROVIDER_USAGE_TYPES = frozenset(('AI_USAGE', 'AI_USAGE_RECORDED', 'AI_PROVIDER_ATTEMPT_FINISHED', 'BRANCH_SUMMARY_METRICS'))
NUMBERS = frozenset(('ttft_ms admission_ms provider_elapsed_ms call_elapsed_ms run_elapsed_ms latency_ms retry_index '
    'candidate_count selected_count excluded_count filtered_count overridden_count ranked_count deduplicated_count '
    'limit global_count project_count unassigned_count proposed_count applied_count stale_count unknown_write_count '
    'ambiguous_count extraction_attempt_count queue_depth message_count before_count after_count summary_count '
    'memory_count document_truncated_count entity_count identifier_count measurement_count context_budget '
    'max_input_budget history_budget effective_history_budget context_attached_count partial_chars save_attempt '
    'output_limit cost_units actual_units reserved_units').split())
ESTIMATES = frozenset('estimated_' + name + '_tokens' for name in ('system', 'summary', 'history', 'memory', 'document', 'knowledge', 'user', 'input'))
CONTEXT_ESTIMATES = frozenset(('input_tokens', 'system_tokens', 'summary_tokens', 'history_tokens', 'memory_tokens', 'document_tokens', 'user_tokens'))
ENUMS = frozenset(('attempt', 'reason', 'result', 'dispatch_state', 'finish_reason', 'prompt_block_reason', 'error_stage',
                   'usage_state', 'cost_state', 'commit_ack', 'purpose', 'task_type', 'previous_status', 'recovery',
                   'subscription_type', 'source', 'mode', 'phase', 'evidence', 'budget_mode'))


def encoded(value):
    import json
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def technical(kind, value, policy):
    value = safe_value(kind, value, policy)
    if value is None or re.search(r'[a-fA-F0-9]{8}-[a-fA-F0-9-]{27}', value): return None
    if value.startswith(('/', '.')) or '..' in value or '://' in value: return None
    return value


def safe_error(value):
    return value if value in APP_ERROR_CODES | PROVIDER_ERROR_CODES else None


class Projection:
    def __init__(self, base: datetime, policy):
        self.base, self.policy, self.aliases = utc(base), policy, {}

    def alias(self, value):
        value = uuid_or_none(value)
        if value is None: return None
        if value not in self.aliases: self.aliases[value] = f'id-{len(self.aliases) + 1}'
        return self.aliases[value]

    def offset(self, value):
        if value is None: return None
        if type(value) is str: value = datetime.fromisoformat(value)
        return round((utc(value) - self.base).total_seconds() * 1000, 3)

    def run(self, run):
        return {**{key: self.alias(getattr(run, key)) for key in ('id', 'user_id', 'conversation_id', 'diagnostic_correlation_id', 'origin_request_id', 'origin_instance_id')},
            'status': run.status, 'provider': technical('provider', run.provider, self.policy),
            'model': technical('model', run.model, self.policy), 'error_code': safe_error(run.error_code),
            'created_offset_ms': 0, 'started_offset_ms': self.offset(run.started_at), 'finished_offset_ms': self.offset(run.finished_at)}

    def event(self, event):
        spec = EVENT_REGISTRY[event.event_type]
        metrics, estimates, usage, metadata = {}, {}, {}, {}
        for key, value in event.metadata.items():
            checked = validate_field(spec.metadata[key], value, self.policy)
            if key in ESTIMATES: estimates[key.removeprefix('estimated_')] = checked
            elif event.event_type == 'AI_FINAL_CONTEXT' and key in CONTEXT_ESTIMATES: estimates[key] = checked
            elif event.event_type in PROVIDER_USAGE_TYPES and key in TOKENS: usage[key] = checked
            elif key in NUMBERS: metrics[key] = checked
            elif key in ENUMS and spec.metadata[key].kind == 'enum': metadata[key] = checked
            elif key in {'provider', 'model'}: metadata[key] = technical(key, checked, self.policy)
        return {**{key: self.alias(getattr(event, key)) for key in LINKS},
            'event_type': event.event_type, 'schema_version': 1, 'category': event.category, 'level': event.level,
            'status': event.status, 'actor_type': event.actor_type, 'offset_ms': self.offset(event.created_at),
            'recorded_offset_ms': self.offset(event.recorded_at), 'duration_ms': event.duration_ms, 'sequence': event.sequence,
            'error_code': safe_error(event.error_code), 'metrics': metrics, 'estimated_tokens': estimates,
            'provider_usage': usage, 'metadata': metadata}
