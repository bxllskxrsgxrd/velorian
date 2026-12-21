"""Run the same behavioral invariants on isolated PostgreSQL and actual S3."""
import asyncio
import sys
from pathlib import Path
import pytest
from sqlalchemy import select
from app.core.database import SessionLocal
from app.core.models import KnowledgeItem
from app.documents.storage import S3FileStorage
from app.knowledge import knowledge

# Reuse the SQLite behavior tests with real S3 instead of copying fault logic.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tests'))
from test_storage_consistency import test_kb_commit_uncertainty_never_loses_persisted_files


@pytest.fixture
def consistency_storage():
    storage = S3FileStorage()
    def keys():
        return {row['Key'] for page in storage.client.get_paginator('list_objects_v2').paginate(Bucket=storage.bucket) for row in page.get('Contents', [])}
    def exists(key):
        from botocore.exceptions import ClientError
        try:
            storage.client.head_object(Bucket=storage.bucket, Key=key)
            return True
        except ClientError as error:
            if error.response['ResponseMetadata']['HTTPStatusCode'] == 404: return False
            raise
    yield storage, keys, exists
    storage.client.close()



def test_shared_kb_object_survives_permanent_deletion(authenticated_client):
    user_id = authenticated_client.get('/api/auth/me').json()['user']['id']
    item = authenticated_client.post('/api/knowledge/files', files={'file': ('shared.txt', b'bytes', 'text/plain')}).json()['item']
    with SessionLocal() as db:
        row = db.get(KnowledgeItem, item['id'])
        key = row.storage_key
        other = KnowledgeItem(user_id=user_id, source_type='file', title='Shared', storage_key=key, current_storage_key=key)
        db.add(other); db.commit()
    assert authenticated_client.delete('/api/knowledge/' + item['id']).status_code == 204
    assert authenticated_client.delete('/api/knowledge/trash/' + item['id']).status_code == 204
    storage = S3FileStorage()
    try:
        assert asyncio.run(storage.get(key)) == b'bytes'
    finally:
        storage.client.close()
