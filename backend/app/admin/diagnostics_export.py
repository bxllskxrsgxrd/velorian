"""Owner-only preparation receipt: committed audit precedes attachment release."""
from uuid import UUID
from fastapi import APIRouter, Depends
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.auth import require_owner
from app.core.config import settings
from app.core.database import get_db
from app.core.errors import AppError
from app.core import diagnostic_context, security_audit
from app.core.event_catalog import EXPORT_PREPARED
from app.core.event_contracts import build_event
from app.core.models import User
from app.generation.diagnostics_export import prepare_export

router = APIRouter(prefix=f'{settings.api_prefix}/admin', tags=['admin'])


@router.post('/generation-runs/{run_id}/diagnostics/export')
def export_generation_diagnostics(run_id: UUID, actor: User = Depends(require_owner), db: Session = Depends(get_db)):
    payload = prepare_export(db, str(run_id))
    # Recheck under the same identity lock used by mandatory audit, after bounded preparation.
    current = db.scalar(select(User).where(User.id == actor.id).with_for_update().execution_options(populate_existing=True))
    if current is None or current.role.value != 'owner' or current.password_hash == '!':
        raise AppError(403, 'INSUFFICIENT_ROLE', 'Недостаточно прав')
    context = diagnostic_context.capture_context()
    links = {key: getattr(context, key) for key in ('correlation_id', 'request_id', 'instance_id')} if context else {}
    event = build_event(EXPORT_PREPARED, level='INFO', status='success', actor_type='user', actor_user_id=actor.id,
        generation_run_id=str(run_id), metadata={'source': 'http', 'result': 'prepared', 'resource_type': 'generation_run',
            'export_bytes': len(payload)}, **links)
    try:
        security_audit.require_event(db, event)
        db.commit()
    except Exception:
        db.rollback()
        raise security_audit.SecurityAuditError() from None
    return Response(payload, media_type='application/json', headers={'Content-Disposition': 'attachment; filename="velorian-diagnostics.json"',
        'Cache-Control': 'no-store', 'Pragma': 'no-cache', 'X-Content-Type-Options': 'nosniff'})
