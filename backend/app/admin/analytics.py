"""Read-only administrative views over persisted observability events."""
from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.admin.admin_users import _user_payload
from app.auth.auth import require_admin
from app.auth.profile import (
    ProfilePeriod, UsageStatus, _period_start, _usage_payload, _usage_totals_payload,
    _usage_event_payload, _activity_event_payload,
)
from app.core.config import settings
from app.core.database import get_db
from app.core.errors import AppError
from app.core.models import User
from app.core.observability import (
    aggregate_ai_usage, paginate_ai_usage_events, paginate_activity_events,
    paginate_ai_usage_users,
)

router = APIRouter(prefix=f"{settings.api_prefix}/admin", tags=["admin"], dependencies=[Depends(require_admin)])


def _scope(
    period: ProfilePeriod = Query(default="30d"),
    user_id: str | None = Query(default=None, alias="userId", max_length=36),
    db: Session = Depends(get_db),
):
    if user_id is not None and db.get(User, user_id) is None:
        raise AppError(404, "USER_NOT_FOUND", "Пользователь не найден")
    return {"user_id": user_id, "start": _period_start(period)}, period


def _usage_scope(
    scope=Depends(_scope),
    provider: str = Query(default="", max_length=32),
    model: str = Query(default="", max_length=160),
    purpose: str = Query(default="", max_length=64),
    status: UsageStatus | None = Query(default=None),
):
    filters, period = scope
    return dict(filters, provider=provider.strip() or None, model=model.strip() or None,
                purpose=purpose.strip() or None, status=status), period


def _page(items, key, total, page, page_size):
    return {key: items, "page": page, "pageSize": page_size, "total": total,
            "totalPages": (total + page_size - 1) // page_size}


def _users(db, ids):
    # A single bounded lookup per page, including nullable event ownership.
    ids = {uid for uid in ids if uid is not None}
    return {user.id: _user_payload(user) for user in db.scalars(select(User).where(User.id.in_(ids)))} if ids else {}


@router.get("/usage")
def get_admin_usage(scope=Depends(_usage_scope), db: Session = Depends(get_db)):
    filters, period = scope
    return _usage_payload(aggregate_ai_usage(db, **filters), period, filters["start"])


@router.get("/usage/users")
def get_admin_usage_users(
    scope=Depends(_usage_scope),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, alias="pageSize", ge=1, le=100),
    db: Session = Depends(get_db),
):
    filters, _ = scope
    rows, total = paginate_ai_usage_users(db, page=page, page_size=page_size, **filters)
    users = _users(db, (uid for uid, _ in rows))
    items = [{"user": users.get(uid), "totals": _usage_totals_payload(totals)} for uid, totals in rows]
    return _page(items, "users", total, page, page_size)


@router.get("/usage/events")
def get_admin_usage_events(
    scope=Depends(_usage_scope),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, alias="pageSize", ge=1, le=100),
    db: Session = Depends(get_db),
):
    filters, _ = scope
    rows, total = paginate_ai_usage_events(db, page=page, page_size=page_size, **filters)
    users = _users(db, (event.user_id for event in rows))
    return _page([dict(_usage_event_payload(event), user=users.get(event.user_id)) for event in rows],
                 "events", total, page, page_size)


@router.get("/activity")
def get_admin_activity(
    scope=Depends(_scope),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, alias="pageSize", ge=1, le=100),
    event_type: str = Query(default="", alias="eventType", max_length=80),
    db: Session = Depends(get_db),
):
    filters, _ = scope
    rows, total = paginate_activity_events(db, page=page, page_size=page_size,
        event_type=event_type.strip() or None, **filters)
    users = _users(db, (event.user_id for event in rows))
    return _page([dict(_activity_event_payload(event), user=users.get(event.user_id)) for event in rows],
                 "events", total, page, page_size)
