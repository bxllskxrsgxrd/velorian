"""One bounded Timeline page, bounded canonical receipts, then export-only projection."""
from decimal import Decimal
from datetime import datetime
import re
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.core.errors import AppError
from app.core.event_contracts import parse_event
from app.core.models import AIUsageEvent
from app.core.observability import _event_policy
from app.generation.export_projection import Projection, encoded
from app.generation.timeline_sql import utc
from app.generation.timeline_models import RunSnapshot, Completeness, SourceInfo
from app.generation.timeline_service import read_timeline

MAX_EXPORT_BYTES = 512 * 1024
PAGE_SIZE = 100


def _receipts(db, run, events, projection, at):
    ids = {event.usage_event_id for event in events if event.usage_event_id}
    if not ids: return []
    at = utc(datetime.fromisoformat(at)) if type(at) is str else utc(at)
    m = AIUsageEvent
    names = ('id', 'status', 'created_at', 'input_tokens', 'output_tokens', 'cached_tokens', 'total_tokens', 'estimated_cost_usd')
    rows = db.execute(select(*(getattr(m, name) for name in names)).where(m.id.in_(ids), m.user_id == run.user_id,
        m.generation_run_id == run.id, m.created_at <= at).order_by(m.created_at, m.id).limit(PAGE_SIZE))
    receipts = []
    for row in rows:
        cost = row.estimated_cost_usd
        cost = format(cost, 'f') if isinstance(cost, Decimal) and cost.is_finite() and 0 <= cost < Decimal('10000000000') else None
        receipts.append({'usage_event_id': projection.alias(row.id), 'status': row.status if row.status in {'success', 'error', 'cancelled'} else None,
            'offset_ms': projection.offset(row.created_at), 'estimated_cost_usd': cost,
            **{key: value if type(value := getattr(row, key)) is int and 0 <= value <= 1_000_000_000_000 else None
               for key in ('input_tokens', 'output_tokens', 'cached_tokens', 'total_tokens')}})
    return receipts


def _document(db, run_id):
    data = read_timeline(db, run_id, page_size=PAGE_SIZE)  # Deliberately never follows next_cursor.
    policy = _event_policy()
    run = RunSnapshot.model_validate({key: data['run'].get(key) for key in RunSnapshot.model_fields})
    projection = Projection(run.created_at, policy)
    completeness = Completeness.model_validate(data['completeness']).model_dump()
    document = {'export_schema_version': 1, 'event_schema_version': 1, 'application': {'name': 'Velorian', 'version': None},
        'privacy': 'pseudonymized_not_anonymous', 'time_basis': 'run_created_at', 'snapshot_offset_ms': projection.offset(data['snapshot_at']),
        'run': projection.run(run), 'entries': [], 'receipts': [], 'receipts_scope': 'bounded_direct_run_attempts',
        'completeness': completeness, 'causal_order': bool(data['causal_order']),
        'truncated': bool(data['has_more'] or any(info['truncated'] for info in data['sources'].values())),
        'sources': {key: SourceInfo.model_validate(data['sources'][key]).model_dump() for key in ('activity', 'ai_usage', 'jsonl')},
        'limitations': ['bounded_timeline_window', 'metadata_allowlist', 'relative_offsets_are_not_durations', 'receipt_cost_is_estimated', 'no_delivery_guarantee']}
    events = []
    for entry in data['entries'][:PAGE_SIZE]:
        try:
            event = parse_event(entry['event'], policy=policy)
            if event.category == 'security' or entry['kind'] not in {'event', 'usage_receipt'}: raise ValueError()
            if entry['link'] not in {'direct_run', 'operation_root'}: raise ValueError()
            projected = projection.event(event)
            document['entries'].append({'id': ('event:' if entry['kind'] == 'event' else 'usage:') + projected['event_id'],
                'kind': entry['kind'], 'link': entry['link'], 'sources': [key for key in entry['sources'] if key in {'activity', 'ai_usage', 'jsonl'}],
                'ordering_evidence': [key for key in entry['ordering_evidence'] if key in {'parent_event_id', 'local_sequence'}], 'event': projected})
            events.append(event)
        except (ValueError, TypeError, KeyError):
            completeness['reasons'].append('export_invalid_record')
    document['receipts'] = _receipts(db, run, events, projection, data['snapshot_at'])
    versions = {event.app_version for event in events if event.app_version is not None}
    if len(versions) == 1:
        version = next(iter(versions))
        if re.fullmatch(r'v?\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]{1,48})?', version) and not re.search(r'[a-fA-F0-9]{8}-[a-fA-F0-9-]{27}', version):
            document['application']['version'] = version
    if data['has_more']: completeness['reasons'].append('timeline_page_limit')
    if len(data['entries']) > PAGE_SIZE: completeness['reasons'].append('timeline_page_limit')
    return document


def prepare_export(db, run_id):
    try:
        document = _document(db, run_id)
        reasons = document['completeness']['reasons']
        while True:
            present = {entry['event']['event_id'] for entry in document['entries'] if entry['kind'] == 'event'}
            for entry in document['entries']:
                parent = entry['event']['parent_event_id']
                entry['event']['parent_in_export'] = parent in present if parent is not None else None
                if parent is not None and parent not in present: reasons.append('export_parent_outside')
            if any(reason.startswith('export_') or reason == 'timeline_page_limit' for reason in reasons):
                document['completeness']['state'] = 'partial'
            document['completeness']['reasons'] = sorted(set(reasons))
            payload = encoded(document)
            if len(payload) <= MAX_EXPORT_BYTES: return payload
            document['truncated'] = True
            reasons.append('export_size_limit')
            if document['entries']: document['entries'].pop()
            elif document['receipts']: document['receipts'].pop()
            else: raise ValueError('export_header_limit')
    except AppError: raise
    except (SQLAlchemyError, ValueError, TypeError, KeyError):
        raise AppError(503, 'DIAGNOSTICS_EXPORT_UNAVAILABLE', 'Не удалось подготовить диагностику') from None
