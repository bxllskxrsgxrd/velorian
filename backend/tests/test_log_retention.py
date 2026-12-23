from dataclasses import replace
from datetime import datetime, timedelta, timezone
from uuid import uuid4
import pytest
from sqlalchemy import select, func
from sqlalchemy.orm import Session
from app.core.config import settings
from app.core.database import Base
from app.core.models import (ActivityEvent, SecurityAuditEvent, AIUsageEvent, AIBudgetDay,
    User,Conversation,Message,GenerationRun,MemoryExtractionRun,AIBudgetReservation)
from test_diagnostic_storage import store

NOW=datetime(2026,12,21,tzinfo=timezone.utc)


def seed(engine):
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        user=User(login='synthetic',email='synthetic@example.test',password_hash='synthetic',created_at=NOW-timedelta(days=500))
        db.add(user);db.flush()
        conversation=Conversation(user_id=user.id);db.add(conversation);db.flush()
        message=Message(conversation_id=conversation.id,role='user',content='synthetic',status='done');db.add(message);db.flush()
        run=GenerationRun(user_id=user.id,conversation_id=conversation.id,branch_anchor_message_id=message.id,
            idempotency_key='synthetic',status='completed',created_at=NOW-timedelta(days=500));db.add(run);db.flush()
        db.add(MemoryExtractionRun(generation_run_id=run.id,user_id=user.id,status='completed',created_at=NOW-timedelta(days=500)))
        db.add(AIBudgetReservation(key='durable',day='2025-01-01',provider='groq',model='synthetic',state='unknown',reserved_units=1))
        for days in (91,90,89):
            db.add(ActivityEvent(id=str(uuid4()),event_type='conversation.created',resource_type='conversation',status='success',created_at=NOW-timedelta(days=days)))
        for days in (181,180):
            db.add(SecurityAuditEvent(id=str(uuid4()),event_type='security.authentication',schema_version=1,
                actor_type='anonymous',status='success',created_at=NOW-timedelta(days=days),envelope='{}'))
        db.add(AIUsageEvent(id=str(uuid4()),purpose='chat',task_type='chat',provider='groq',model='synthetic',prompt_version='chat:v1',
            status='success',input_tokens=1,output_tokens=1,total_tokens=2,latency_ms=1,estimated_cost_usd='0.00000001',created_at=NOW-timedelta(days=500)))
        db.add(AIBudgetDay(day='2025-01-01',subject='app',spent_units=1,reserved_units=0,blocked_unknown=False))
        db.commit()


def test_retention_utc_boundary_batches_and_canonical_finances_survive(store):
    from app.core.telemetry_retention import clean_cycle
    seed(store)
    config=replace(settings,observability_cleanup_batch_size=1,observability_cleanup_max_batches=1)
    clean_cycle(store,config,now=NOW)
    with Session(store) as db:
        assert db.scalar(select(func.count()).select_from(ActivityEvent))==2
        assert db.scalar(select(func.count()).select_from(AIUsageEvent))==1
        assert db.scalar(select(func.count()).select_from(AIBudgetDay))==1
        for model in [User,Conversation,Message,GenerationRun,MemoryExtractionRun,AIBudgetReservation]:
            assert db.scalar(select(func.count()).select_from(model))==1
    clean_cycle(store,config,now=NOW)
    clean_cycle(store,config,now=NOW.astimezone(timezone(timedelta(hours=5))))
    with Session(store) as db:
        assert db.scalar(select(func.count()).select_from(ActivityEvent))==2
        assert db.scalar(select(func.count()).select_from(SecurityAuditEvent))==1


@pytest.mark.parametrize('name,value',[
    ('observability_user_retention_days',0),('observability_cleanup_batch_size',0),
    ('observability_cleanup_max_batches',10001),('observability_log_quota_bytes',1),
    ('observability_log_critical_fraction',.5),('observability_maintenance_interval_seconds',float('nan'))])
def test_invalid_retention_configuration_is_rejected(name,value):
    with pytest.raises(ValueError):replace(settings,**{name:value}).validate_observability()


def test_retention_rolls_back_delete_failure_and_recovers_next_cycle(store):
    from sqlalchemy import text
    from app.core.telemetry_retention import clean_cycle
    seed(store)
    with store.begin() as connection:
        if store.dialect.name=='postgresql':
            connection.execute(text("CREATE FUNCTION reject_retention() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'synthetic'; END $$"))
            connection.execute(text('CREATE TRIGGER reject_retention BEFORE DELETE ON activity_events FOR EACH ROW EXECUTE FUNCTION reject_retention()'))
        else:connection.execute(text("CREATE TRIGGER reject_retention BEFORE DELETE ON activity_events BEGIN SELECT RAISE(ABORT,'synthetic'); END"))
    with pytest.raises(Exception):clean_cycle(store,settings,now=NOW)
    with Session(store) as db:assert db.scalar(select(func.count()).select_from(ActivityEvent))==3
    with store.begin() as connection:
        connection.execute(text('DROP TRIGGER reject_retention ON activity_events' if store.dialect.name=='postgresql' else 'DROP TRIGGER reject_retention'))
    clean_cycle(store,settings,now=NOW)
    with Session(store) as db:
        assert db.scalar(select(func.count()).select_from(ActivityEvent))==2
        assert db.scalar(select(func.count()).select_from(SecurityAuditEvent))==1


def test_postgresql_locked_old_row_is_skipped_then_cleaned(store):
    if store.dialect.name!='postgresql':pytest.skip('Real PostgreSQL row lock semantics')
    from app.core.telemetry_retention import clean_cycle
    seed(store)
    with store.connect() as locked:
        transaction=locked.begin()
        locked.execute(select(ActivityEvent.id).order_by(ActivityEvent.created_at).limit(1).with_for_update())
        clean_cycle(store,settings,now=NOW)
        with Session(store) as db:assert db.scalar(select(func.count()).select_from(ActivityEvent))==3
        transaction.rollback()
    clean_cycle(store,settings,now=NOW)
    with Session(store) as db:assert db.scalar(select(func.count()).select_from(ActivityEvent))==2


def test_unknown_historical_activity_and_role_receipts_are_not_classified_as_user(store):
    from app.core.telemetry_retention import clean_cycle
    seed(store)
    with Session(store) as db:
        for kind in ['legacy.unclassified','admin.role_changed']:
            db.add(ActivityEvent(event_type=kind,resource_type='user',status='success',created_at=NOW-timedelta(days=1000)))
        db.commit()
    clean_cycle(store,settings,now=NOW)
    with Session(store) as db:
        assert {'legacy.unclassified','admin.role_changed'}<=set(db.scalars(select(ActivityEvent.event_type)))


def test_known_agent_activity_uses_30_day_boundary(store):
    from app.core.telemetry_retention import clean_cycle
    seed(store)
    with Session(store) as db:
        for days in (31,30):db.add(ActivityEvent(event_type='CONTEXT_BUILD_FINISHED',resource_type='generation',status='success',created_at=NOW-timedelta(days=days)))
        db.commit()
    clean_cycle(store,settings,now=NOW)
    with Session(store) as db:
        assert db.scalar(select(func.count()).select_from(ActivityEvent).where(ActivityEvent.event_type=='CONTEXT_BUILD_FINISHED'))==1
