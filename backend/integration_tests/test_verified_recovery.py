import json
import os
import subprocess
import shutil
import sys
import time
from pathlib import Path
from uuid import uuid4
import boto3
import psycopg
from psycopg import sql
from botocore.config import Config

BACKEND = Path(__file__).resolve().parents[1]
CONTAINER = 'velorian-pr4-recovery-postgres-1'
PG = dict(host='127.0.0.1', port=55439, dbname='velorian_integration', user='velorian_test', password='velorian_test_only')


def test_complete_offline_backup_restore_and_operator_erasure(isolated_services, tmp_path):
    names = ['pr4_source_'+uuid4().hex, 'pr4_restored_'+uuid4().hex]
    buckets = ['pr4-'+uuid4().hex, 'pr4-'+uuid4().hex]
    s3 = boto3.client('s3', endpoint_url='http://127.0.0.1:59009', region_name='us-east-1',
        aws_access_key_id='velorian_test', aws_secret_access_key='velorian_test_only_s3',
        config=Config(connect_timeout=2, read_timeout=3, retries={'total_max_attempts': 1}))
    created_db, created_buckets = [], []
    def environment(index):
        return dict(PATH=os.environ['PATH'], PYTHONPATH=str(BACKEND), PYTHON_DOTENV_DISABLED='1',
            APP_ENV='test', DATABASE_URL='postgresql+psycopg://velorian_test:velorian_test_only@127.0.0.1:55439/'+names[index],
            FILE_STORAGE_DRIVER='s3', S3_ENDPOINT='http://127.0.0.1:59009', S3_REGION='us-east-1', S3_BUCKET=buckets[index],
            S3_ACCESS_KEY='velorian_test', S3_SECRET_KEY='velorian_test_only_s3', GROQ_API_KEY='', GEMINI_API_KEY='',
            AUTH_SECRET='isolated-recovery-test-secret-'+str(index), COOKIE_SECURE='false', ALLOW_REGISTRATION='true',
            AI_PAID_CALLS_ENABLED='false', AI_USER_DAILY_BUDGET_USD='10', AI_APP_DAILY_BUDGET_USD='20',
            AI_RECOVERY_HOLD_PATH=str(tmp_path / ('target-hold' if index else 'source-hold') / 'ai.hold'),
            OBSERVABILITY_LOG_PATH=str(tmp_path/('log'+str(index)+'.jsonl')), RATE_LIMIT_REQUESTS='10000')
    def run(args, index, **overrides):
        result = subprocess.run([sys.executable, *args], env=dict(environment(index), **overrides), cwd=BACKEND,
            capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, (result.stdout[-3000:], result.stderr[-3000:])
        return result
    def operation(command, index, report, *extra):
        return run(['-m', 'app.operations', command, '--report', str(report), *extra], index)
    try:
        with psycopg.connect(**PG, autocommit=True) as db:
            for name in names:
                db.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(name))); created_db.append(name)
        for bucket in buckets:
            s3.create_bucket(Bucket=bucket); created_buckets.append(bucket)
        data_path = tmp_path / 'synthetic.json'
        run(['integration_tests/recovery_fixture.py', 'seed', str(data_path)], 0)
        revision = '2299f38+PR4-worktree'
        common = ['--bundle', str(tmp_path/'bundle'), '--pg-container', CONTAINER,
            '--pg-user', PG['user'], '--app-revision', revision, '--writers-stopped']
        operation('backup', 0, tmp_path/'backup-report.json', *common, '--database', names[0])
        shutil.copytree(tmp_path/'bundle', tmp_path/'copied-bundle')
        common[1] = str(tmp_path/'copied-bundle')
        operation('verify', 0, tmp_path/'copy-verification.json', '--bundle', str(tmp_path/'copied-bundle'), '--app-revision', revision)
        # Simulate paid spending AFTER the backup without an external AI request.
        run(['-c', "from app.providers.ai_budget import BudgetLedger; from app.core.database import engine; from decimal import Decimal; b=BudgetLedger(engine,user_limit=10,app_limit=20); b.reserve(key='after-backup',user_id='"+json.loads(data_path.read_text())['alice']['user']+"',provider='mock',model='mock',amount=Decimal('1')); b.mark_dispatched('after-backup'); b.finalize('after-backup',Decimal('1'))"], 0)
        started = time.monotonic()
        operation('restore', 1, tmp_path/'restore-report.json', *common, '--database', names[1])
        run(['integration_tests/recovery_fixture.py', 'verify', str(data_path)], 1, AI_PAID_CALLS_ENABLED='true')
        elapsed = round(time.monotonic() - started, 3)
        operation('reconcile', 1, tmp_path/'inventory.json')
        inventory = json.loads((tmp_path/'inventory.json').read_text())
        assert not inventory['missing'] and inventory['diagnostic_only']
        data = json.loads(data_path.read_text())
        assert inventory['unreferenced'] == [data['orphan']]
        # Explicit offline dry-run, erasure, then individually selected file deletion.
        bob = data['bob']['user']
        operation('purge-user', 1, tmp_path/'purge-plan.json', '--user-id', bob, '--writers-stopped')
        operation('purge-user', 1, tmp_path/'purge-result.json', '--user-id', bob, '--writers-stopped', '--execute')
        plan = json.loads((tmp_path/'purge-plan.json').read_text())
        assert plan['keys']
        for i, key in enumerate(plan['keys']):
            operation('delete-user-object', 1, tmp_path/f'delete-{i}.json', '--user-id', bob, '--key', key, '--writers-stopped', '--execute')
        with psycopg.connect(**dict(PG, dbname=names[1])) as db:
            assert db.execute('SELECT count(*) FROM users WHERE id=%s', (bob,)).fetchone()[0] == 0
            assert db.execute('SELECT count(*) FROM structured_memory_items WHERE user_id=%s', (bob,)).fetchone()[0] == 0
            assert db.execute('SELECT count(*) FROM conversations WHERE user_id=%s', (bob,)).fetchone()[0] == 0
        report = json.loads((tmp_path/'restore-report.json').read_text())
        report.update(startup_and_http_validation_seconds=elapsed, inventory=inventory, operator_erasure_verified=True,
            source='synthetic PostgreSQL/S3 only', production_measurement=False)
        Path('/tmp/velorian-pr4-recovery-results.json').write_text(json.dumps(report, indent=2))
    finally:
        for bucket in created_buckets:
            for page in s3.get_paginator('list_objects_v2').paginate(Bucket=bucket):
                objects = [{'Key': row['Key']} for row in page.get('Contents', [])]
                if objects: s3.delete_objects(Bucket=bucket, Delete={'Objects': objects})
            s3.delete_bucket(Bucket=bucket)
        s3.close()
        with psycopg.connect(**PG, autocommit=True) as db:
            for name in created_db:
                db.execute(sql.SQL('DROP DATABASE {} WITH (FORCE)').format(sql.Identifier(name)))
