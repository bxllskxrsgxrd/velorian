from dataclasses import replace
from uuid import uuid4
import pytest
from sqlalchemy import create_engine,select
from sqlalchemy.orm import Session
from app.core import diagnostic_context as dc,observability
from app.core.config import settings
from app.core.database import SessionLocal
from app.core.models import AIUsageEvent,AIBudgetDay,AIBudgetReservation
from app.providers.ai_budget import BudgetLedger
from test_context_diagnostics import events


@pytest.mark.parametrize('known',[False,True])
def test_usage_projection_preserves_unknowns_and_does_not_duplicate_accounting(authenticated_client,caplog,known):
    uid=authenticated_client.get('/api/auth/me').json()['user']['id'];identity=str(uuid4());model=settings.groq_model
    kwargs=dict(event_id=identity,user_id=uid,conversation_id=None,correlation_id=None,purpose='chat',task_type='chat',provider='groq',
        model=model,prompt_version='chat:v1',reasoning_effort=None,status='success',input_tokens=5 if known else None,
        output_tokens=2 if known else None,cached_tokens=None,latency_ms=1,
        pricing={'groq':{model:{'input_per_million_usd':'1','output_per_million_usd':'1'}}})
    with dc.diagnostic_scope(replace(dc.DiagnosticContext.for_request(),user_id=uid)):
        assert observability.record_ai_usage_event(**kwargs)
        assert not observability.record_ai_usage_event(**kwargs)
    event,=events(caplog,'AI_USAGE_RECORDED')
    assert event['usage_event_id']==identity
    assert event['metadata']['cost_state']==('known' if known else 'unknown')
    assert event['metadata']['cost_units']==(700 if known else None)
    with SessionLocal() as db:
        rows=list(db.scalars(select(AIUsageEvent).where(AIUsageEvent.id==identity)))
        assert len(rows)==1 and rows[0].cached_tokens is None
        assert (rows[0].estimated_cost_usd is not None)==known


def test_ledger_overrun_projection_reports_full_actual_units_without_new_spend(tmp_path,caplog):
    engine=create_engine(f'sqlite:///{tmp_path}/ledger.db')
    for model in [AIBudgetDay,AIBudgetReservation]:model.__table__.create(engine)
    ledger=BudgetLedger(engine,user_limit='1',app_limit='1');uid=str(uuid4());identity=str(uuid4())
    try:
        assert ledger.reserve(key='synthetic',user_id=uid,provider='groq',model=settings.groq_model,amount='0.00000001',event_id=identity)
        ledger.mark_dispatched('synthetic');ledger.mark_sent('synthetic')
        with dc.diagnostic_scope(replace(dc.DiagnosticContext.for_request(),user_id=uid)):
            ledger.finalize('synthetic','0.00000002');ledger.finalize('synthetic','0.00000002')
        event,=events(caplog,'AI_BUDGET_RESERVATION_EXCEEDED')
        assert event['metadata']['actual_units']==2 and event['metadata']['reserved_units']==1
        assert event['usage_event_id']==identity
        with Session(engine) as db:
            receipt=db.get(AIBudgetReservation,'synthetic')
            assert receipt.actual_units==2 and receipt.state=='settled'
    finally:engine.dispose()


def test_unknown_finalization_retains_conservative_reserve(tmp_path,caplog):
    import asyncio
    from app.providers.paid_calls import PaidPermit,finish
    engine=create_engine(f'sqlite:///{tmp_path}/unknown.db')
    for model in [AIBudgetDay,AIBudgetReservation]:model.__table__.create(engine)
    ledger=BudgetLedger(engine,user_limit='1',app_limit='1');uid=str(uuid4());identity=str(uuid4())
    try:
        ledger.reserve(key='unknown',user_id=uid,provider='groq',model=settings.groq_model,amount='0.00000001',event_id=identity)
        ledger.mark_dispatched('unknown')
        permit=PaidPermit(ledger,'unknown','groq',settings.groq_model,{},1)
        with dc.diagnostic_scope(replace(dc.DiagnosticContext.for_request(),user_id=uid,usage_event_id=identity)):
            asyncio.run(finish(permit,None))
        event,=events(caplog,'AI_BUDGET_FINALIZATION')
        assert event['metadata']['cost_state']=='unknown' and event['metadata']['actual_units'] is None
        assert event['metadata']['reserved_units']==1 and event['metadata']['commit_ack']=='confirmed'
        with Session(engine) as db:
            row=db.get(AIBudgetReservation,'unknown');assert row.state=='unknown' and row.reserved_units==1
    finally:engine.dispose()
