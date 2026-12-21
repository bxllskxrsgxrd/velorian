"""Run these same invariants on SQLite and isolated PostgreSQL (PR2_TEST_PG=1)."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from threading import Barrier
from uuid import uuid4
import os
import pytest
from sqlalchemy import create_engine, text
from app.core.database import Base
from app.core.errors import AppError

@pytest.fixture
def budget_engine(tmp_path):
    schema = 'pr2_' + uuid4().hex
    if os.environ.get('PR2_TEST_PG') == '1':
        url = 'postgresql+psycopg://velorian_test:velorian_test_only@127.0.0.1:55439/velorian_integration'
        admin = create_engine(url)
        with admin.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA {schema}'))
        engine = create_engine(url, connect_args={'options': f'-csearch_path={schema} -clock_timeout=5000'})
    else:
        engine = create_engine(f'sqlite:///{tmp_path}/budget.db', connect_args={'timeout': 10})
    for name in ('ai_budget_days', 'ai_budget_reservations'):
        assert name in Base.metadata.tables, 'Durable reservation tables are missing'
        Base.metadata.tables[name].create(engine)
    yield engine
    engine.dispose()
    if os.environ.get('PR2_TEST_PG') == '1':
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA {schema} CASCADE'))
        admin.dispose()

def ledger(engine, user='1', app='2'):
    from app.providers.ai_budget import BudgetLedger
    return BudgetLedger(engine, user_limit=Decimal(user), app_limit=Decimal(app))

def reserve(store, key, amount='0.6', user='alice', now=None):
    return store.reserve(key=key, user_id=user, provider='mock', model='mock', amount=Decimal(amount), now=now)

def test_user_and_application_limits(budget_engine):
    store = ledger(budget_engine)
    assert reserve(store, 'a')
    with pytest.raises(AppError) as denied: reserve(store, 'b')
    assert denied.value.code == 'AI_USER_BUDGET_EXHAUSTED'
    assert reserve(store, 'c', user='bob')
    assert reserve(store, 'd', user='carol')
    with pytest.raises(AppError) as denied: reserve(store, 'e', user='dave')
    assert denied.value.code == 'AI_APP_BUDGET_EXHAUSTED'

def test_finalize_is_exact_idempotent_and_records_full_overrun(budget_engine):
    store = ledger(budget_engine)
    reserve(store, 'a', '0.1')
    store.mark_dispatched('a')
    store.finalize('a', Decimal('1.00000001'))
    store.finalize('a', Decimal('1.00000001'))
    with budget_engine.connect() as conn:
        assert conn.execute(text("SELECT spent_units, reserved_units FROM ai_budget_days WHERE subject = 'app'")).one() == (100000001, 0)
    with pytest.raises(AppError): reserve(store, 'b', '0.00000001')

@pytest.mark.parametrize('dispatched', [False, True])
def test_crash_and_restart_never_replay_or_free_reservation(budget_engine, dispatched):
    reserve(ledger(budget_engine), 'a')
    if dispatched: ledger(budget_engine).mark_dispatched('a')
    restarted = ledger(budget_engine)
    assert not reserve(restarted, 'a')
    with pytest.raises(AppError): reserve(restarted, 'new')

def test_unknown_cost_preserves_reserve_but_proven_unsent_can_release(budget_engine):
    store = ledger(budget_engine)
    reserve(store, 'sent'); store.mark_dispatched('sent')
    store.finalize('sent', None)
    store.finalize('sent', None, confirmed_not_sent=True)
    with pytest.raises(AppError): reserve(store, 'blocked')
    reserve(store, 'unsent', '0.2')
    store.finalize('unsent', None, confirmed_not_sent=True)
    assert reserve(store, 'freed', '0.3')

def test_finalization_after_midnight_stays_in_reservation_period(budget_engine):
    before = datetime(2026, 12, 20, 23, 59, tzinfo=timezone.utc)
    store = ledger(budget_engine)
    reserve(store, 'old', now=before); store.mark_dispatched('old')
    assert reserve(store, 'new', now=before + timedelta(minutes=2))
    store.finalize('old', Decimal('0.4'))
    with budget_engine.connect() as conn:
        assert conn.execute(text("SELECT day, spent_units, reserved_units FROM ai_budget_days WHERE subject = 'app' ORDER BY day")).all() == [('2026-12-20', 40000000, 0), ('2026-12-21', 0, 60000000)]

def test_concurrent_first_day_creation_and_last_budget(budget_engine):
    store = ledger(budget_engine, app='1')
    barrier = Barrier(8)
    def attempt(i):
        barrier.wait()
        try: return reserve(store, f'key-{i}', user=f'user-{i}')
        except AppError: return False
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(attempt, range(8))) == 1
    with budget_engine.connect() as conn:
        assert conn.scalar(text("SELECT count(*) FROM ai_budget_days WHERE subject = 'app'")) == 1

def test_concurrent_reserve_and_finalize(budget_engine):
    store = ledger(budget_engine, user='2')
    reserve(store, 'initial', '1'); store.mark_dispatched('initial')
    barrier = Barrier(2)
    def settle():
        barrier.wait(); store.finalize('initial', Decimal('0.4'))
    def admit():
        barrier.wait(); return reserve(store, 'next', '1')
    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.submit(settle), pool.submit(admit)
        a.result(); assert b.result()
    with budget_engine.connect() as conn:
        assert conn.execute(text("SELECT spent_units, reserved_units FROM ai_budget_days WHERE subject = 'app'")).one() == (40000000, 100000000)

def test_migration_preserves_usage_and_imports_history_once(budget_engine):
    from app.core.budget_migration import create_ai_budgets
    with budget_engine.begin() as conn:
        conn.execute(text('CREATE TABLE ai_usage_events (id VARCHAR(36) PRIMARY KEY, user_id VARCHAR(36), estimated_cost_usd NUMERIC(18,8), created_at TIMESTAMP)'))
        for key, user, cost in [('known', 'alice', '0.125'), ('unknown', 'bob', None)]:
            conn.execute(text('INSERT INTO ai_usage_events VALUES (:key, :user, :cost, :now)'), dict(key=key, user=user, cost=cost, now=datetime.now(timezone.utc).isoformat(sep=' ')))
        create_ai_budgets(conn); create_ai_budgets(conn)
        assert conn.scalar(text("SELECT spent_units FROM ai_budget_days WHERE subject = 'app'")) == 12500000
        assert conn.scalar(text("SELECT blocked_unknown FROM ai_budget_days WHERE subject = 'app'"))
        assert conn.scalar(text('SELECT count(*) FROM ai_usage_events')) == 2
        assert conn.scalar(text('SELECT count(*) FROM ai_budget_reservations')) == 2
    with pytest.raises(AppError) as denied: reserve(ledger(budget_engine), 'blocked')
    assert denied.value.code == 'AI_BUDGET_HISTORY_UNKNOWN'


def test_confirmed_sent_is_distinct_from_dispatch_intent(budget_engine):
    store = ledger(budget_engine)
    reserve(store, 'confirmed')
    store.mark_dispatched('confirmed')
    with budget_engine.connect() as conn:
        assert conn.scalar(text("SELECT sent_at FROM ai_budget_reservations WHERE key = 'confirmed'")) is None
    store.mark_sent('confirmed')
    store.finalize('confirmed', None)
    with budget_engine.connect() as conn:
        assert conn.scalar(text("SELECT sent_at FROM ai_budget_reservations WHERE key = 'confirmed'")) is not None
        assert conn.scalar(text("SELECT reserved_units FROM ai_budget_days WHERE subject = 'app'")) == 60000000


def test_concurrent_duplicate_reservations_and_settlements(budget_engine):
    store = ledger(budget_engine)
    barrier = Barrier(8)
    def admit(_):
        barrier.wait(); return reserve(store, 'same')
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(admit, range(8))) == 1
    store.mark_dispatched('same')
    barrier = Barrier(8)
    def settle(_):
        barrier.wait(); store.finalize('same', Decimal('0.2'))
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(settle, range(8)))
    with budget_engine.connect() as conn:
        assert conn.execute(text("SELECT spent_units, reserved_units FROM ai_budget_days WHERE subject = 'app'")).one() == (20000000, 0)


def test_migration_does_not_reimport_new_ledger_linked_usage(budget_engine):
    from app.core.budget_migration import create_ai_budgets
    store = ledger(budget_engine)
    store.reserve(key='new', user_id='alice', provider='mock', model='mock', amount=Decimal('0.6'), event_id='paid')
    store.mark_dispatched('new'); store.finalize('new', Decimal('0.125'))
    with budget_engine.begin() as conn:
        conn.execute(text('CREATE TABLE ai_usage_events (id VARCHAR(36) PRIMARY KEY, user_id VARCHAR(36), estimated_cost_usd NUMERIC(18,8), created_at TIMESTAMP)'))
        conn.execute(text("INSERT INTO ai_usage_events VALUES ('paid', 'alice', 0.125, :now)"), {'now': datetime.now(timezone.utc).isoformat(sep=' ')})
        create_ai_budgets(conn); create_ai_budgets(conn)
        assert conn.scalar(text("SELECT spent_units FROM ai_budget_days WHERE subject = 'app'")) == 12500000
        assert conn.scalar(text('SELECT count(*) FROM ai_budget_reservations')) == 1


def test_full_migration_lifecycle_preserves_user_and_usage(budget_engine):
    from sqlalchemy.orm import Session
    from app.core.models import User, AIUsageEvent
    from app.core.migrations import run_migrations, MIGRATIONS, SCHEMA_MIGRATIONS
    Base.metadata.create_all(budget_engine)
    user_id, event_id = str(uuid4()), str(uuid4())
    with Session(budget_engine) as db:
        db.add(User(id=user_id, login='existing', email='existing@example.com', password_hash='unchanged-test-hash', role='user'))
        db.flush()
        db.add(AIUsageEvent(id=event_id, user_id=user_id, purpose='chat', task_type='chat',
            provider='mock', model='mock', prompt_version='test', status='success', latency_ms=1,
            estimated_cost_usd=Decimal('0.125')))
        db.commit()
    with budget_engine.begin() as conn:
        run_migrations(conn); run_migrations(conn)
        assert conn.scalar(text('SELECT count(*) FROM schema_migrations')) == len(MIGRATIONS)
        assert conn.execute(text('SELECT login, password_hash, role FROM users WHERE id = :user'), {'user': user_id}).one() == ('existing', 'unchanged-test-hash', 'user')
        assert conn.scalar(text('SELECT count(*) FROM ai_usage_events')) == 1
        assert conn.scalar(text("SELECT spent_units FROM ai_budget_days WHERE subject = 'app'")) == 12500000
