import asyncio
from uuid import uuid4
import pytest
from sqlalchemy import select, update
from app.core.database import SessionLocal
from app.core.models import User, RoleChangeAudit, KnowledgeItem
from app.auth.auth import hash_password


@pytest.fixture(autouse=True)
def restore_owner_role(client):
    with SessionLocal() as db:
        previous = set(db.scalars(select(User.id).where(User.role == 'owner')))
    yield
    with SessionLocal() as db:
        db.execute(update(User).where(User.role == 'owner', User.id.not_in(previous)).values(role='user'))
        db.commit()


def test_offline_purge_removes_account_and_memory_preserves_other_owner(authenticated_client):
    from app.operations.user_data import purge_user
    from app.core.models import StructuredMemoryItem, AIBudgetDay
    user_id = authenticated_client.get('/api/auth/me').json()['user']['id']
    other = str(uuid4())
    with SessionLocal() as db:
        owner = db.scalar(select(User).where(User.role == 'owner'))
        if owner is not None:
            other = owner.id
        else:
            db.add(User(id=other, login=other, email=other+'@example.com', password_hash=hash_password('strong-password'), role='owner'))
        db.flush()
        db.add(RoleChangeAudit(actor_user_id=other, target_user_id=user_id, old_role='user', new_role='admin'))
        db.add(StructuredMemoryItem(user_id=user_id, category='preferences', name='language', value='ru'))
        db.add(KnowledgeItem(user_id=user_id, source_type='file', title='Private', storage_key='users/'+user_id+'/file'))
        db.commit()
    plan = purge_user(user_id, writers_stopped=True, execute=False)
    assert plan['keys'] == ['users/'+user_id+'/file']
    result = purge_user(user_id, writers_stopped=True, execute=True)
    with SessionLocal() as db:
        assert db.get(User, user_id) is None
        assert db.get(User, other).role == 'owner'
        assert not db.scalars(select(StructuredMemoryItem).where(StructuredMemoryItem.user_id == user_id)).all()
        assert not db.scalars(select(KnowledgeItem).where(KnowledgeItem.user_id == user_id)).all()
        audit = db.scalar(select(RoleChangeAudit).where(RoleChangeAudit.actor_user_id == other))
        assert audit.target_user_id != user_id
        assert db.get(User, audit.target_user_id).password_hash == '!'
    assert authenticated_client.get('/api/auth/me').status_code == 401
    with pytest.raises(ValueError): purge_user(other, writers_stopped=True, execute=True)
