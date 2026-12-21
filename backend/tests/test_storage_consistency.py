import asyncio
from uuid import uuid4
import pytest
from sqlalchemy import event, select
from app.core.database import SessionLocal, get_db
from app.core.models import KnowledgeItem
from app.main import app
from app.documents.storage import LocalFileStorage
from app.knowledge import knowledge


@pytest.fixture
def consistency_storage(tmp_path):
    storage = LocalFileStorage(tmp_path)
    def keys(): return set(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob('*') if p.is_file())
    return storage, keys, lambda key: (tmp_path / key).exists()


@pytest.mark.parametrize('operation', ['upload', 'text', 'file'])
@pytest.mark.parametrize('commit_result', ['before', 'after'])
def test_kb_commit_uncertainty_never_loses_persisted_files(authenticated_client, monkeypatch, consistency_storage, operation, commit_result):
    storage, stored_keys, exists = consistency_storage
    monkeypatch.setattr(knowledge, 'get_file_storage', lambda: storage)
    client = authenticated_client
    item = client.post('/api/knowledge/files', files={'file': ('original.txt', b'original', 'text/plain')}).json()['item']
    saved = stored_keys()
    def failing_db():
        with SessionLocal() as db:
            original = db.commit
            def fail():
                if commit_result == 'after': original()
                raise RuntimeError('synthetic commit acknowledgement')
            db.commit = fail
            yield db
    app.dependency_overrides[get_db] = failing_db
    try:
        with pytest.raises(RuntimeError):
            if operation == 'upload': client.post('/api/knowledge/files', files={'file': ('new.txt', b'new', 'text/plain')})
            elif operation == 'text': client.patch('/api/knowledge/' + item['id'], json={'content': 'edited'})
            else: client.put('/api/knowledge/' + item['id'] + '/file', files={'file': ('new.txt', b'new', 'text/plain')})
    finally:
        app.dependency_overrides.pop(get_db, None)
    user_id = client.get('/api/auth/me').json()['user']['id']
    with SessionLocal() as db:
        keys = set()
        for row in db.scalars(select(KnowledgeItem).where(KnowledgeItem.user_id == user_id)):
            keys.update(key for key in (row.storage_key, row.current_storage_key) if key)
        for key in keys: assert exists(key), 'A committed DB reference lost its object'
    if commit_result == 'before':
        assert stored_keys() == saved


def test_compensation_keeps_unknown_and_referenced_objects(authenticated_client, tmp_path, caplog):
    from app.documents import consistency
    storage = LocalFileStorage(tmp_path)
    user = authenticated_client.get('/api/auth/me').json()['user']['id']
    key = 'users/' + user + '/shared'
    asyncio.run(storage.save(key, b'shared', 'text/plain'))
    with SessionLocal() as db:
        db.add_all([KnowledgeItem(user_id=user, source_type='file', title=str(i), storage_key=key) for i in range(2)])
        db.commit()
    asyncio.run(consistency.compensate([(storage, key)]))
    assert (tmp_path / key).exists()
    def unavailable(): raise OSError('database unavailable')
    asyncio.run(consistency.compensate([(storage, key)], session_factory=unavailable))
    assert (tmp_path / key).exists()
    assert 'STORAGE_COMPENSATION_RETAINED' in caplog.text


def test_compensation_excludes_concurrent_reference_creation(authenticated_client, tmp_path):
    from app.documents import consistency
    user = authenticated_client.get('/api/auth/me').json()['user']['id']
    key = 'users/' + user + '/race'
    class RacingStorage(LocalFileStorage):
        async def delete(self, candidate):
            with SessionLocal() as db:
                db.add(KnowledgeItem(user_id=user, source_type='file', title='racer', storage_key=candidate))
                with pytest.raises(Exception) as busy: db.commit()
                assert getattr(busy.value, 'code', None) == 'STORAGE_REFERENCE_BUSY'
            await super().delete(candidate)
    storage = RacingStorage(tmp_path)
    asyncio.run(storage.save(key, b'race', 'text/plain'))
    asyncio.run(consistency.compensate([(storage, key)]))
    assert not (tmp_path / key).exists()
    key += '-pending'
    # Conversely a reference already flushed but not committed prevents deletion.
    asyncio.run(storage.save(key, b'new', 'text/plain'))
    with SessionLocal() as db:
        db.add(KnowledgeItem(user_id=user, source_type='file', title='pending', storage_key=key)); db.flush()
        asyncio.run(consistency.compensate([(storage, key)]))
        assert (tmp_path / key).exists()
        db.rollback()


def test_failed_compensation_retains_object_and_diagnostic(tmp_path, caplog):
    from app.documents import consistency
    class UnavailableDelete(LocalFileStorage):
        async def delete(self, key): raise OSError('synthetic unavailable S3')
    storage = UnavailableDelete(tmp_path)
    asyncio.run(storage.save('candidate', b'bytes', 'text/plain'))
    asyncio.run(consistency.compensate([(storage, 'candidate')]))
    assert (tmp_path/'candidate').read_bytes() == b'bytes'
    assert 'STORAGE_COMPENSATION_FAILED' in caplog.text


def test_reference_prepared_before_cleanup_cannot_publish_missing_object(authenticated_client, tmp_path):
    from app.documents import consistency
    user = authenticated_client.get('/api/auth/me').json()['user']['id']
    key = 'users/'+user+'/late'
    storage = LocalFileStorage(tmp_path)
    asyncio.run(storage.save(key, b'bytes', 'text/plain'))
    row = KnowledgeItem(user_id=user, source_type='file', title='Pending', storage_key=key)
    asyncio.run(consistency.compensate([(storage, key)]))
    with SessionLocal() as db:
        with pytest.raises(Exception) as rejected:
            db.add(row); db.commit()
        assert getattr(rejected.value, 'code', None) == 'STORAGE_REFERENCE_BUSY'
