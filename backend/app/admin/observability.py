"""Read-only bounded administrative projections. Never reads messages or accepts paths."""
import base64
import hashlib
from datetime import timedelta
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse
from fastapi.encoders import jsonable_encoder
from sqlalchemy import func, literal, select, union_all
from sqlalchemy.orm import Session, load_only

from app.admin.analytics import _page
from app.auth.auth import require_admin
from app.auth.profile import ProfilePeriod, _period_start
from app.core.config import settings
from app.core.database import get_db
from app.core.errors import AppError
from app.core.event_catalog import APP_ERROR_CODES, EVENT_REGISTRY
from app.core.models import AIUsageEvent, GenerationRun, GenerationRunStatus, RoleChangeAudit, SecurityAuditEvent, User
from app.core.observability import _event_policy, _usage_columns, _usage_totals
from app.generation.timeline_jsonl import read_window
from app.generation.timeline_service import _cursor, _encoded
from app.generation.timeline_sql import safe_value, utc, uuid_or_none

router = APIRouter(prefix=f"{settings.api_prefix}/admin", tags=["admin"], dependencies=[Depends(require_admin)])
AGENT_TYPES = frozenset(name for name, spec in EVENT_REGISTRY.items() if spec.category == 'agent')
SECURITY_TYPES = frozenset(name for name, spec in EVENT_REGISTRY.items() if spec.category == 'security')
AgentStatus = Literal['started', 'success', 'error', 'cancelled', 'skipped', 'queued', 'running', 'completed',
                      'failed', 'stopped', 'interrupted', 'granted', 'denied', 'prepared']


def _response(value):
    return JSONResponse(jsonable_encoder(value), headers={'Cache-Control': 'no-store', 'Pragma': 'no-cache'})


def _type_filter(value, allowed):
    if value and value not in allowed:
        raise AppError(422, 'OBSERVABILITY_FILTER_INVALID', 'Неизвестный тип события')


def _usage(db, runs):
    """One grouped query per bounded page; only direct run AND owner links count."""
    if not runs:
        return {}
    rows = db.execute(select(AIUsageEvent.generation_run_id, *_usage_columns())
        .join(GenerationRun, (GenerationRun.id == AIUsageEvent.generation_run_id) & (GenerationRun.user_id == AIUsageEvent.user_id))
        .where(GenerationRun.id.in_([run.id for run in runs])).group_by(AIUsageEvent.generation_run_id))
    return {row[0]: _usage_totals(row[1:]) for row in rows}


@router.get('/generation-runs')
def generations(
    period: ProfilePeriod = Query(default='30d'),
    user_id: UUID | None = Query(default=None, alias='userId'),
    run_id: UUID | None = Query(default=None, alias='runId'),
    provider: str = Query(default='', max_length=32),
    model: str = Query(default='', max_length=160),
    status: GenerationRunStatus | None = Query(default=None),
    page: int = Query(default=1, ge=1, le=100000),
    page_size: int = Query(default=20, alias='pageSize', ge=1, le=100),
    db: Session = Depends(get_db),
):
    m = GenerationRun
    filters = []
    start = _period_start(period)
    if start: filters.append(m.created_at >= start)
    for column, value in ((m.id, str(run_id) if run_id else None), (m.user_id, str(user_id) if user_id else None),
                          (m.provider, provider.strip() or None), (m.model, model.strip() or None), (m.status, status)):
        if value is not None: filters.append(column == value)
    total = db.scalar(select(func.count()).select_from(m).where(*filters)) or 0
    runs = list(db.scalars(select(m).options(load_only(m.id, m.user_id, m.created_at, m.started_at, m.finished_at,
        m.provider, m.model, m.status, m.error_code)).where(*filters).order_by(m.created_at.desc(), m.id.desc())
        .offset((page - 1) * page_size).limit(page_size)))
    users = dict(db.execute(select(User.id, User.login).where(User.id.in_({run.user_id for run in runs}))).all()) if runs else {}
    usage, policy, items = _usage(db, runs), _event_policy(), []
    for run in runs:
        totals = usage.get(run.id)
        items.append(dict(id=run.id, user={'id': run.user_id, 'login': users[run.user_id]} if run.user_id in users else None,
            createdAt=utc(run.created_at), startedAt=utc(run.started_at) if run.started_at else None,
            # GenerationRun has no durable monotonic duration. Never reconstruct it from UTC (LOG.3.2).
            finishedAt=utc(run.finished_at) if run.finished_at else None, durationMs=None,
            provider=safe_value('provider', run.provider, policy), model=safe_value('model', run.model, policy), status=run.status.value,
            errorCode=run.error_code if run.error_code in APP_ERROR_CODES else None,
            usage=dict(requestCount=totals['request_count'] if totals else 0,
                **{out: totals[key] if totals else None for out, key in [('inputTokens','input_tokens'), ('outputTokens','output_tokens'),
                    ('cachedTokens','cached_tokens'), ('totalTokens','total_tokens')]},
                knownCostUsd=format(totals['estimated_cost_usd'], 'f') if totals and totals['estimated_cost_usd'] is not None else None,
                unknownCostCount=totals['unknown_cost_count'] if totals else 0, unknownTokenCount=totals['unknown_token_count'] if totals else 0)))
    return _response(_page(items, 'runs', total, page, page_size))


@router.get('/agent-activity')
def agent_activity(
    period: ProfilePeriod = Query(default='30d'),
    user_id: UUID | None = Query(default=None, alias='userId'),
    event_type: str = Query(default='', alias='eventType', max_length=80),
    status: AgentStatus | None = Query(default=None),
    cursor: str | None = Query(default=None, max_length=1024),
    page_size: int = Query(default=20, alias='pageSize', ge=1, le=100),
):
    _type_filter(event_type, AGENT_TYPES)
    # Same bounded snapshot cursor semantics as LOG.4, bound to the exact filter set.
    scope = hashlib.sha256(_encoded([period, str(user_id), event_type, status]).encode()).hexdigest()
    at, offset, prior_view = _cursor(cursor, scope)
    days = {'7d': 7, '30d': 30, '90d': 90, 'all': None}[period]
    start = at - timedelta(days=days) if days else None
    def include(event):
        return (event.category == 'agent' and event.created_at <= at and (start is None or event.created_at >= start)
            and (user_id is None or event.user_id == str(user_id)) and (not event_type or event.event_type == event_type)
            and (status is None or event.status == status))
    events, info = read_window(settings.observability_log_path, settings.observability_log_backup_count, _event_policy(), include)
    unique, rejected = {}, set()
    for event in events:
        if event.event_id in rejected: continue
        if event.event_id in unique and unique[event.event_id] != event:
            unique.pop(event.event_id)
            rejected.add(event.event_id)
        else: unique[event.event_id] = event
    ordered = sorted(unique.values(), key=lambda event: (event.created_at, event.event_id), reverse=True)
    view = hashlib.sha256(_encoded([event.model_dump(mode='json') for event in ordered]).encode()).hexdigest()
    if prior_view is not None and (view != prior_view or offset > len(ordered)):
        raise AppError(409, 'TIMELINE_CHANGED', 'История изменилась; обновите список')
    entries, size = [], 0
    for event in ordered[offset:offset + page_size]:
        value = event.model_dump(mode='json')
        size += len(_encoded(value).encode())
        if size > 480 * 1024: break
        entries.append(value)
    next_offset = offset + len(entries)
    more = next_offset < len(ordered)
    next_cursor = base64.urlsafe_b64encode(_encoded(dict(v=1, run=scope, at=at.isoformat(), offset=next_offset, view=view)).encode()).decode() if more else None
    partial = bool(rejected or info.truncated or info.invalid_records or info.legacy_records or info.state != 'available')
    return _response(dict(events=entries, source=info.model_dump(), completeness='partial' if partial else 'unknown',
        conflicts=len(rejected), snapshot_at=at, next_cursor=next_cursor, has_more=more))


@router.get('/security')
def security(
    period: ProfilePeriod = Query(default='30d'),
    actor_id: UUID | None = Query(default=None, alias='actorUserId'),
    subject_id: UUID | None = Query(default=None, alias='subjectUserId'),
    event_type: str = Query(default='', alias='eventType', max_length=80),
    status: Literal['success', 'denied'] | None = Query(default=None),
    page: int = Query(default=1, ge=1, le=100000),
    page_size: int = Query(default=20, alias='pageSize', ge=1, le=100),
    db: Session = Depends(get_db),
):
    _type_filter(event_type, SECURITY_TYPES)
    s, r = SecurityAuditEvent, RoleChangeAudit
    # Explicit projections from the two canonical stores. Never read envelopes or Activity duplicates.
    audit = select(s.id, s.event_type.label('eventType'), s.actor_type.label('actorType'), s.actor_user_id.label('actorUserId'),
        s.subject_user_id.label('subjectUserId'), s.status, s.error_code.label('errorCode'), s.created_at.label('createdAt'),
        literal('security_audit').label('source'), literal(None).label('oldRole'), literal(None).label('newRole'))
    roles = select(r.id, literal('admin.role_changed'), literal('user'), r.actor_user_id, r.target_user_id, literal('success'),
        literal(None), r.created_at, literal('role_change_audit'), r.old_role, r.new_role)
    rows = union_all(audit, roles).subquery()
    filters = []
    start = _period_start(period)
    if start: filters.append(rows.c.createdAt >= start)
    for column, value in ((rows.c.actorUserId, str(actor_id) if actor_id else None), (rows.c.subjectUserId, str(subject_id) if subject_id else None),
                          (rows.c.eventType, event_type or None), (rows.c.status, status)):
        if value is not None: filters.append(column == value)
    total = db.scalar(select(func.count()).select_from(rows).where(*filters)) or 0
    page_rows = db.execute(select(rows).where(*filters).order_by(rows.c.createdAt.desc(), rows.c.id.desc())
        .offset((page - 1) * page_size).limit(page_size)).mappings()
    items = []
    for row in page_rows:
        if row['eventType'] not in SECURITY_TYPES or row['status'] not in {'success', 'denied'}: continue
        item = dict(row)
        for key in ('id', 'actorUserId', 'subjectUserId'): item[key] = uuid_or_none(item[key])
        item['errorCode'] = item['errorCode'] if item['errorCode'] in APP_ERROR_CODES else None
        item['actorType'] = item['actorType'] if item['actorType'] in {'user', 'agent', 'system', 'operator', 'anonymous'} else None
        for key in ('oldRole', 'newRole'): item[key] = item[key] if item[key] in {'user', 'admin', 'owner'} else None
        item['createdAt'] = utc(item['createdAt'])
        items.append(item)
    return _response(_page(items, 'events', total, page, page_size))
