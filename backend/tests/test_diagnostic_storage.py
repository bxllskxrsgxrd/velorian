import json
import os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4
import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.exc import IntegrityError
from app.core.database import Base
from app.core.models import ActivityEvent, AIUsageEvent
from app.core import diagnostic_context as dc
from app.core.activity_telemetry import activity_snapshot, persist_activity_batch

@pytest.fixture
def store(tmp_path):
    admin = None
    if os.environ.get('LOG21_TEST_PG') == '1':
        url = 'postgresql+psycopg://velorian_test:velorian_test_only@127.0.0.1:55439/velorian_integration'
        admin = create_engine(url); schema = 'log21_' + uuid4().hex
        with admin.begin() as c: c.execute(text(f'CREATE SCHEMA {schema}'))
        engine = create_engine(url, connect_args={'options': f'-csearch_path={schema} -clock_timeout=5000'})
    else: engine = create_engine(f'sqlite:///{tmp_path}/store.db', connect_args={'timeout': 10})
    yield engine
    engine.dispose()
    if admin:
        with admin.begin() as c: c.execute(text(f'DROP SCHEMA {schema} CASCADE'))
        admin.dispose()

def migrate(store):
    from app.core.diagnostic_migration import migrate_diagnostics
    with store.begin() as c: migrate_diagnostics(c)

def test_fresh_schema_matches_idempotent_migration(store):
    Base.metadata.create_all(store); migrate(store); migrate(store)
    from app.core.migrations import run_migrations, MIGRATIONS
    with store.begin() as c:
        run_migrations(c); run_migrations(c)
        assert c.scalar(text('SELECT count(*) FROM schema_migrations')) == len(MIGRATIONS)
    assert 'diagnostic_correlation_id' in {c['name'] for c in inspect(store).get_columns('generation_runs')}

def test_historical_and_partial_schema_preserves_data(store):
    with store.begin() as c:
        for table in ('generation_runs', 'ai_usage_events', 'activity_events'):
            c.execute(text(f'CREATE TABLE {table} (id VARCHAR(36) PRIMARY KEY, correlation_id VARCHAR(128), amount NUMERIC(18,8), created_at TIMESTAMP)'))
            c.execute(text(f"INSERT INTO {table} VALUES (:id, 'legacy-client-value', 1.00000001, CURRENT_TIMESTAMP)"), {'id': str(uuid4())})
        c.execute(text('ALTER TABLE generation_runs ADD COLUMN diagnostic_correlation_id VARCHAR(36) CONSTRAINT ck_generation_runs_diagnostic_correlation_id CHECK (diagnostic_correlation_id IS NULL OR length(diagnostic_correlation_id) = 36)'))
    migrate(store); migrate(store)
    with store.connect() as c:
        for table in ('generation_runs', 'ai_usage_events', 'activity_events'):
            row = c.execute(text(f'SELECT correlation_id, amount, diagnostic_correlation_id FROM {table}')).one()
            assert row[0] == 'legacy-client-value' and str(row[1]).startswith('1.00000001') and row[2] is None

@pytest.mark.parametrize('bad', ['column', 'index', 'check'])
def test_incompatible_partial_schema_is_rejected(store, bad):
    if bad == 'index': Base.metadata.create_all(store)
    else:
        with store.begin() as c:
            for table in ('generation_runs', 'ai_usage_events', 'activity_events'):
                c.execute(text(f'CREATE TABLE {table} (id VARCHAR(36) PRIMARY KEY, created_at TIMESTAMP)'))
    with store.begin() as c:
        if bad == 'index':
            c.execute(text('DROP INDEX ix_generation_runs_diagnostic_root'))
            c.execute(text('CREATE INDEX ix_generation_runs_diagnostic_root ON generation_runs (correlation_id)'))
        elif bad == 'column':
            c.execute(text('ALTER TABLE generation_runs ADD COLUMN origin_instance_id INTEGER'))
        else:
            c.execute(text('ALTER TABLE generation_runs ADD COLUMN diagnostic_correlation_id VARCHAR(36)'))
    with pytest.raises(RuntimeError): migrate(store)

def test_activity_roundtrip_replay_conflict_and_concurrency(store, caplog):
    Base.metadata.create_all(store); factory = sessionmaker(store)
    root = dc.DiagnosticContext.for_request()
    with dc.diagnostic_scope(root): snapshot = activity_snapshot(user_id=None, event_type='conversation.created', resource_type='conversation')
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(lambda _: persist_activity_batch([snapshot], factory), range(4))) == 1
    changed = json.loads(snapshot); changed['row']['resource_type'] = 'project'
    assert persist_activity_batch([json.dumps(changed)], factory) == 0
    assert 'ACTIVITY_EVENT_PERSIST_FAILED' in caplog.text
    with factory() as db:
        row = db.get(ActivityEvent, json.loads(snapshot)['row']['id'])
        assert row.diagnostic_correlation_id == root.correlation_id
        assert row.resource_type == 'conversation' and row.recorded_at is None
        assert json.loads(row.diagnostic_envelope) == json.loads(snapshot)['diagnostic']
        assert row.diagnostic_schema_version == 1

def test_utf8_database_limit_and_accounting(store, monkeypatch):
    Base.metadata.create_all(store)
    from app.core import observability
    factory = sessionmaker(store); monkeypatch.setattr(observability, 'SessionLocal', factory)
    with dc.diagnostic_scope(dc.DiagnosticContext.for_request()):
        event_id = str(uuid4())
        assert observability.record_ai_usage_event(event_id=event_id, user_id=None, conversation_id=None,
            correlation_id='legacy', purpose='chat', task_type='chat', provider='groq', model='synthetic',
            prompt_version='chat:v1', reasoning_effort=None, status='cancelled', input_tokens=None,
            output_tokens=None, cached_tokens=None, latency_ms=1)
    with factory() as db:
        row = db.get(AIUsageEvent, event_id)
        assert row.diagnostic_correlation_id is not None and row.generation_run_id is None
        assert row.input_tokens is None and row.estimated_cost_usd is None
    with pytest.raises(IntegrityError):
        with store.begin() as c:
            c.execute(text("INSERT INTO activity_events (id,event_type,resource_type,status,created_at,diagnostic_envelope) VALUES (:id,'auth.login','user','success',CURRENT_TIMESTAMP,:value)"), {'id': str(uuid4()), 'value': 'я' * 4097})

def test_persistent_run_root_survives_cache_eviction_and_restart(authenticated_client):
    from test_independent_generations import _seed_generation
    from app.core.database import SessionLocal
    from app.core.models import GenerationRun
    from app.generation.generation_tasks import GenerationTaskManager
    from app.generation.generation_runs import get_or_create_generation_run
    ids = _seed_generation(authenticated_client)
    with SessionLocal() as db:
        old = db.get(GenerationRun, ids['run_id'])
        db.expunge(old)
        args = dict(user_id=old.user_id, conversation_id=old.conversation_id,
            branch_anchor_message_id=old.branch_anchor_message_id, idempotency_key=old.idempotency_key, assistant_message_id=old.assistant_message_id)
    root = dc.DiagnosticContext.for_request()
    # Historical rows never acquire an invented origin on a later bind.
    manager = GenerationTaskManager()
    with dc.diagnostic_scope(root):
        assert manager.bind_diagnostic_context(ids['run_id'], ids['user_id'], ids['conversation_id'], persisted_run=old).correlation_id == root.correlation_id
    with SessionLocal() as db: assert db.get(GenerationRun, ids['run_id']).diagnostic_correlation_id is None
    # Seed a confirmed persisted origin, then exercise the normal duplicate path.
    with SessionLocal() as db:
        run = db.get(GenerationRun, ids['run_id']); run.diagnostic_correlation_id = root.correlation_id
        run.origin_request_id = root.request_id; run.origin_instance_id = root.instance_id; db.commit(); db.refresh(run); db.expunge(run)
    for manager in [manager, GenerationTaskManager()]:
        manager._diagnostic_contexts.clear()
        current = dc.DiagnosticContext.for_request()
        with dc.diagnostic_scope(current):
            bound = manager.bind_diagnostic_context(ids['run_id'], ids['user_id'], ids['conversation_id'], persisted_run=run)
            assert bound.correlation_id == root.correlation_id and bound.request_id == current.request_id
            duplicate, created = get_or_create_generation_run(**args)
            assert not created and duplicate.origin_request_id == root.request_id


def test_new_run_origin_is_atomic_and_immutable(authenticated_client):
    from test_independent_generations import _seed_generation
    from app.core.database import SessionLocal
    from app.core.models import GenerationRun
    from app.generation.generation_runs import get_or_create_generation_run
    root = dc.DiagnosticContext.for_request()
    with dc.diagnostic_scope(root): ids = _seed_generation(authenticated_client)
    with SessionLocal() as db:
        run = db.get(GenerationRun, ids['run_id'])
        assert (run.diagnostic_correlation_id, run.origin_request_id, run.origin_instance_id) == (root.correlation_id, root.request_id, root.instance_id)
        args = dict(user_id=run.user_id, conversation_id=run.conversation_id, branch_anchor_message_id=run.branch_anchor_message_id,
                    assistant_message_id=run.assistant_message_id, idempotency_key=run.idempotency_key)
    with dc.diagnostic_scope(dc.DiagnosticContext.for_request()):
        same, created = get_or_create_generation_run(**args)
        assert not created and same.diagnostic_correlation_id == root.correlation_id and same.origin_request_id == root.request_id


def test_optional_context_failure_never_discards_usage(store, monkeypatch):
    Base.metadata.create_all(store)
    from app.core import observability
    factory = sessionmaker(store); monkeypatch.setattr(observability, 'SessionLocal', factory)
    def broken(): raise ValueError('PRIVATE_CONTEXT')
    monkeypatch.setattr(dc, 'capture_context', broken)
    identity = str(uuid4())
    args = dict(event_id=identity, user_id=None, conversation_id=None, correlation_id='legacy', purpose='chat', task_type='chat',
        provider='groq', model='synthetic', prompt_version='chat:v1', reasoning_effort=None, status='success',
        input_tokens=10, output_tokens=5, cached_tokens=None, latency_ms=1,
        pricing={'groq': {'synthetic': {'input_per_million_usd': '1', 'output_per_million_usd': '1'}}})
    assert observability.record_ai_usage_event(**args)
    assert not observability.record_ai_usage_event(**args)
    with factory() as db:
        row = db.get(AIUsageEvent, identity)
        assert row.diagnostic_correlation_id is None and row.total_tokens == 15
        assert str(row.estimated_cost_usd) == '0.00001500'


def test_ambiguous_commit_does_not_retry_and_replay_is_safe(store):
    Base.metadata.create_all(store)
    factory = sessionmaker(store)
    snapshot = activity_snapshot(user_id=None, event_type='auth.login', resource_type='user')
    commits = []
    class Uncertain:
        def __init__(self): self.db = factory()
        def __enter__(self): return self
        def __exit__(self, *_): self.db.close()
        def __getattr__(self, k): return getattr(self.db, k)
        def commit(self):
            self.db.commit(); commits.append(True); raise OSError('PRIVATE_COMMIT')
    from app.core.telemetry_writer import WriteFailure
    with pytest.raises(WriteFailure, match='unknown_commit'): persist_activity_batch([snapshot], Uncertain)
    assert len(commits) == 1 and persist_activity_batch([snapshot], factory) == 0


def test_failed_migration_never_writes_marker(store):
    Base.metadata.create_all(store)
    from app.core.migrations import run_migrations, MIGRATIONS, SCHEMA_MIGRATIONS
    target = next(i for i, (version, _) in enumerate(MIGRATIONS) if version == '20261224_01_diagnostic_links')
    with store.begin() as c:
        SCHEMA_MIGRATIONS.create(c)
        for version, _ in MIGRATIONS[:target]:
            c.execute(SCHEMA_MIGRATIONS.insert().values(version=version, applied_at=__import__('datetime').datetime.now(__import__('datetime').timezone.utc)))
        c.execute(text('DROP INDEX ix_generation_runs_diagnostic_root'))
        c.execute(text('CREATE UNIQUE INDEX ix_generation_runs_diagnostic_root ON generation_runs (diagnostic_correlation_id)'))
    with pytest.raises(RuntimeError):
        with store.begin() as c: run_migrations(c)
    with store.connect() as c:
        assert c.scalar(text('SELECT count(*) FROM schema_migrations')) == target

def test_concurrent_run_creation_keeps_winning_origin(store, monkeypatch):
    Base.metadata.create_all(store)
    from app.core.models import User, Conversation, Message
    from app.generation import generation_runs
    factory = sessionmaker(store, expire_on_commit=False)
    monkeypatch.setattr(generation_runs, 'SessionLocal', factory)
    with factory() as db:
        user = User(login='isolated-origin', email='origin@example.invalid', password_hash='synthetic')
        db.add(user); db.flush()
        chat = Conversation(user_id=user.id, title='Synthetic origin')
        db.add(chat); db.flush()
        anchor = Message(conversation_id=chat.id, role='user', content='synthetic', status='done')
        db.add(anchor); db.flush(); anchor.branch_group_id = anchor.id
        assistant = Message(conversation_id=chat.id, role='assistant', content='', status='streaming', reply_to_id=anchor.id)
        db.add(assistant); db.commit()
        args = dict(user_id=user.id, conversation_id=chat.id, branch_anchor_message_id=anchor.id,
                    assistant_message_id=assistant.id, idempotency_key='same-key')
    roots = [dc.DiagnosticContext.for_request() for _ in range(4)]
    def create(root):
        with dc.diagnostic_scope(root): return generation_runs.get_or_create_generation_run(**args)
    with ThreadPoolExecutor(max_workers=4) as pool: results = list(pool.map(create, roots))
    assert sum(created for _, created in results) == 1
    assert len({r.id for r, _ in results}) == 1
    assert len({r.diagnostic_correlation_id for r, _ in results}) == 1
    winner = next(r for r, created in results if created)
    assert (winner.diagnostic_correlation_id, winner.origin_request_id, winner.origin_instance_id) in {
        (r.correlation_id, r.request_id, r.instance_id) for r in roots}
