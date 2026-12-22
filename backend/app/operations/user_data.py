"""Explicit offline erasure. Object removal is separate, one operator-selected key."""
from uuid import uuid4
from sqlalchemy import delete, select, update, or_
from app.core.database import SessionLocal
from app.core.models import User, RoleChangeAudit, KnowledgeItem, Attachment, Conversation, ActivityEvent
from app.documents.consistency import deleting_keys, referenced_keys
from app.core import security_audit as security
from app.core import diagnostic_context as diagnostics


def purge_user(user_id, *, writers_stopped, execute=False):
    if not writers_stopped:
        raise ValueError('All writers must be stopped')
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.id == user_id).with_for_update())
        if user is None:
            raise ValueError('Unknown user')
        if user.role == 'owner':
            raise ValueError('Owner transfer must be agreed before erasure')
        keys = set(db.scalars(select(Attachment.storage_key).join(Conversation,
            Attachment.conversation_id == Conversation.id).where(Conversation.user_id == user_id)))
        for column in (KnowledgeItem.storage_key, KnowledgeItem.current_storage_key):
            keys.update(db.scalars(select(column).where(KnowledgeItem.user_id == user_id)))
        plan = dict(user_id=user_id, keys=sorted(key for key in keys if key), executed=execute,
            budget_history_retained=True, backup_erasure_required=True)
        if not execute:
            return plan
        security.anonymize(db, user_id)
        db.execute(delete(ActivityEvent).where(ActivityEvent.user_id == user_id))
        db.execute(update(RoleChangeAudit).where(or_(RoleChangeAudit.actor_user_id == user_id,
            RoleChangeAudit.target_user_id == user_id)).values(diagnostic_correlation_id=None, request_id=None,
                instance_id=None, correlation_id=None))
        audit = db.scalar(select(RoleChangeAudit.id).where(or_(
            RoleChangeAudit.actor_user_id == user_id, RoleChangeAudit.target_user_id == user_id)).limit(1))
        if audit:
            # Keep role-change facts without retaining an authenticatable account or
            # allowing the old JWT subject to remain valid. No mapping is persisted.
            anonymous = str(uuid4())
            db.add(User(id=anonymous, login='erased-'+anonymous, email=anonymous+'@erased.invalid',
                password_hash='!', role='user'))
            db.flush()
            for column in (RoleChangeAudit.actor_user_id, RoleChangeAudit.target_user_id):
                db.execute(update(RoleChangeAudit).where(column == user_id).values({column: anonymous}))
        with diagnostics.diagnostic_scope(diagnostics.DiagnosticContext.for_request()):
            security.require_event(db, security.make_event('security.account_purged', status='success', actor_type='operator', source='cli'))
        db.execute(delete(User).where(User.id == user_id))
        db.commit()  # A failure never starts any object deletion.
        return plan


async def delete_user_object(user_id, key, storage, *, writers_stopped):
    if not writers_stopped or not key.startswith('users/' + user_id + '/'):
        raise ValueError('Offline owned key required')
    with deleting_keys([key]) as owned:
        if key not in owned:
            raise ValueError('Object has an active writer')
        with SessionLocal() as db:
            if db.get(User, user_id) is not None or referenced_keys(db, [key]):
                raise ValueError('Account or shared references still exist')
        await storage.delete(key)
