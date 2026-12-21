"""Quiesced PostgreSQL/S3 bundles. No source writes and no automatic object deletion."""
import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path
from datetime import datetime, timezone
from sqlalchemy import select, text
from app.core.config import settings
from app.core.database import engine, SessionLocal
from app.core.migrations import MIGRATIONS, SCHEMA_MIGRATIONS
from app.core.models import Attachment, KnowledgeItem
from app.documents.consistency import referenced_keys
from app.documents.storage import S3FileStorage


def digest(path):
    with Path(path).open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def write_manifest(root, metadata):
    root = Path(root)
    files = metadata.pop('files')
    metadata['checksums'] = {name: digest(root / name) for name in files}
    path = root / 'manifest.json'
    path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding='utf-8')
    (root / 'READY').write_text(digest(path), encoding='ascii')


def verify_bundle(root, revision):
    root = Path(root).resolve()
    if (root / 'READY').read_text(encoding='ascii') != digest(root / 'manifest.json'):
        raise ValueError('Incomplete or damaged manifest')
    metadata = json.loads((root / 'manifest.json').read_text(encoding='utf-8'))
    if metadata['application_revision'] != revision:
        raise ValueError('Application revision mismatch')
    for name, checksum in metadata['checksums'].items():
        path = (root / name).resolve()
        if not path.is_relative_to(root) or not path.is_file() or digest(path) != checksum:
            raise ValueError('Backup integrity check failed')
    for obj in metadata['objects']:
        if obj['file'] not in metadata['checksums'] or not obj['file'].startswith('objects/'):
            raise ValueError('Unverified object in manifest')
    return metadata


def pg_command(container, command, user, database=None, *, source=None, output=None):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', container):
        raise ValueError('Invalid PostgreSQL container')
    args = ['docker', 'exec'] + (['-i'] if source else []) + [container, command, '-U', user]
    if database:
        args += ['-d', database]
    if command == 'pg_dump': args += ['-Fc', '--no-owner', '--no-acl']
    elif command == 'pg_dumpall': args += ['--globals-only', '--no-role-passwords']
    elif command == 'pg_restore': args += ['--exit-on-error', '--single-transaction', '--no-owner', '--no-acl']
    subprocess.run(args, stdin=source, stdout=output or subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, check=True)


def require_offline_database():
    with engine.connect() as conn:
        if engine.dialect.name == 'postgresql' and conn.scalar(text(
            "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
            "AND pid <> pg_backend_pid() AND backend_type='client backend'")):
            raise ValueError('Other database clients are connected; offline state unconfirmed')


def verify_pg_target(container, user, database):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', container):
        raise ValueError('Invalid PostgreSQL container')
    query = "SELECT system_identifier::text || ':' || current_database() || ':' || (SELECT oid::text FROM pg_database WHERE datname=current_database()) FROM pg_control_system()"
    with engine.connect() as conn:
        expected = conn.scalar(text(query))
    actual = subprocess.run(['docker', 'exec', container, 'psql', '-XAt', '-U', user,
        '-d', database, '-c', query], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, text=True).stdout.strip()
    if actual != expected:
        raise ValueError('Dump/restore container and configured database differ')


def inventory(storage=None):
    storage = storage or S3FileStorage()
    with SessionLocal() as db:
        references = referenced_keys(db)
        legacy = set(db.scalars(select(Attachment.storage_path).where(Attachment.storage_path != '')))
        legacy.update(db.scalars(select(KnowledgeItem.storage_path).where(KnowledgeItem.storage_path.is_not(None), KnowledgeItem.storage_path != '')))
    objects = set()
    for page in storage.client.get_paginator('list_objects_v2').paginate(Bucket=storage.bucket):
        objects.update(obj['Key'] for obj in page.get('Contents', []))
    return dict(missing=sorted(references - objects), unreferenced=sorted(objects - references),
        referenced_count=len(references), object_count=len(objects), legacy_paths=sorted(legacy))


def backup(root, *, container, database, user, revision, writers_stopped):
    if not writers_stopped or settings.file_storage_driver != 's3':
        raise ValueError('Quiesced S3-backed application required')
    require_offline_database()
    verify_pg_target(container, user, database)
    root = Path(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    storage = S3FileStorage()
    try:
        report = inventory(storage)
        if report['missing'] or report['legacy_paths']:
            raise ValueError('Missing objects or unsupported legacy local paths')
        with engine.connect() as conn:
            migrations = sorted(conn.scalars(select(SCHEMA_MIGRATIONS.c.version)))
        if migrations != sorted(version for version, _ in MIGRATIONS):
            raise ValueError('Migration compatibility is not confirmed')
        for name, command, db in [('postgres.dump', 'pg_dump', database), ('roles.sql', 'pg_dumpall', None)]:
            with (root / name).open('wb') as output:
                pg_command(container, command, user, db, output=output)
        (root / 'objects').mkdir(mode=0o700)
        objects = []
        for page in storage.client.get_paginator('list_objects_v2').paginate(Bucket=storage.bucket):
            for entry in page.get('Contents', []):
                key = entry['Key']
                name = 'objects/' + hashlib.sha256(key.encode()).hexdigest()
                response = storage.client.get_object(Bucket=storage.bucket, Key=key)
                body = response['Body']
                try:
                    with (root / name).open('wb') as output:
                        while chunk := body.read(1024 * 1024): output.write(chunk)
                finally:
                    body.close()
                if (root / name).stat().st_size != entry['Size']:
                    raise ValueError('S3 object changed during backup')
                objects.append(dict(key=key, file=name, size=entry['Size'], content_type=response.get('ContentType', 'application/octet-stream')))
        metadata = dict(application_revision=revision, migrations=migrations, objects=objects,
            created_at=datetime.now(timezone.utc).isoformat(), inventory=report,
            files=['postgres.dump', 'roles.sql'] + [obj['file'] for obj in objects])
        write_manifest(root, metadata)
        return dict(objects=len(objects), manifest_sha256=digest(root / 'manifest.json'))
    finally:
        storage.client.close()


def restore(root, *, container, database, user, revision, writers_stopped):
    started = time.monotonic()
    if not writers_stopped or settings.ai_paid_calls_enabled or settings.file_storage_driver != 's3':
        raise ValueError('Stopped writers and disabled AI are mandatory')
    require_offline_database()
    verify_pg_target(container, user, database)
    metadata = verify_bundle(root, revision)
    if metadata['migrations'] != sorted(version for version, _ in MIGRATIONS):
        raise ValueError('Unsupported migration version')
    with engine.connect() as conn:
        if conn.scalar(text("SELECT count(*) FROM pg_tables WHERE schemaname = 'public'")):
            raise ValueError('Restore target database must be empty')
    storage = S3FileStorage()
    try:
        if storage.client.list_objects_v2(Bucket=storage.bucket, MaxKeys=1).get('KeyCount', 0):
            raise ValueError('Restore target bucket must be empty')
        hold = settings.ai_recovery_hold_path
        hold.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with hold.open('x', encoding='utf-8') as output:
            output.write('AI blocked: restored provider spending and reservations require reconciliation\n')
        with (Path(root) / 'postgres.dump').open('rb') as source:
            pg_command(container, 'pg_restore', user, database, source=source)
        for obj in metadata['objects']:
            with (Path(root) / obj['file']).open('rb') as source:
                storage.client.put_object(Bucket=storage.bucket, Key=obj['key'], Body=source, ContentType=obj['content_type'])
        report = inventory(storage)
        if report['missing']:
            raise ValueError('Restored reference verification failed')
        # Read back the entire restored payload, not just ETags (multipart ETags are not hashes).
        for obj in metadata['objects']:
            body = storage.client.get_object(Bucket=storage.bucket, Key=obj['key'])['Body']
            checksum = hashlib.sha256()
            try:
                while chunk := body.read(1024 * 1024): checksum.update(chunk)
            finally:
                body.close()
            if checksum.hexdigest() != metadata['checksums'][obj['file']]:
                raise ValueError('Restored object checksum mismatch')
        return dict(objects=len(metadata['objects']), restore_seconds=round(time.monotonic() - started, 3), ai_hold=True)
    finally:
        storage.client.close()
