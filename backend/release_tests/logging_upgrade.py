"""Run as a test-only script with an explicitly isolated DATABASE_URL. Never downgrade DDL."""
import argparse
import hashlib
import json
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from uuid import uuid4
from sqlalchemy import MetaData, Table, inspect, select, text
from app.core.database import SessionLocal, engine, init_database


def canonical(value):
    if isinstance(value,datetime):return value.isoformat()
    if isinstance(value,Decimal):return str(value)
    if isinstance(value,bytes):return value.hex()
    return value


def snapshot(columns=None):
    metadata=MetaData();result={}
    for name in sorted(inspect(engine).get_table_names()):
        if name=='schema_migrations' or (columns is not None and name not in columns):continue
        table=Table(name,metadata,autoload_with=engine)
        names=columns[name]['columns'] if columns else list(table.c.keys())
        with engine.connect() as connection:
            rows=[list(map(canonical,row)) for row in connection.execute(select(*(table.c[n] for n in names)))]
        encoded=json.dumps(sorted(rows,key=lambda row:json.dumps(row,sort_keys=True)),sort_keys=True)
        result[name]={'columns':names,'count':len(rows),'digest':hashlib.sha256(encoded.encode()).hexdigest()}
    return result


def seed_operational():
    from app.core.models import User,Conversation,Message,GenerationRun,MemoryExtractionRun,RoleChangeAudit,AIUsageEvent
    from app.providers.ai_budget import BudgetLedger
    from app.core.config import settings
    with SessionLocal() as db:
        user=db.scalar(select(User).where(User.login=='alpha00'))
        conversation=db.scalar(select(Conversation).where(Conversation.user_id==user.id))
        message=Message(conversation_id=conversation.id,role='user',content='synthetic upgrade preservation',status='done');db.add(message);db.flush()
        run=GenerationRun(user_id=user.id,conversation_id=conversation.id,branch_anchor_message_id=message.id,idempotency_key='log7-upgrade',status='completed')
        db.add(run);db.flush();db.add(MemoryExtractionRun(generation_run_id=run.id,user_id=user.id,status='completed'))
        db.add(RoleChangeAudit(actor_user_id=user.id,target_user_id=user.id,old_role='user',new_role='owner'))
        identity=str(uuid4())
        db.add(AIUsageEvent(id=identity,user_id=user.id,conversation_id=conversation.id,purpose='chat',task_type='chat',provider='groq',
            model=settings.groq_model,prompt_version='chat:v1',status='success',input_tokens=3,output_tokens=2,total_tokens=5,latency_ms=1,estimated_cost_usd=Decimal('.00000500')))
        db.commit();uid=user.id
    ledger=BudgetLedger(engine,user_limit=10,app_limit=20)
    ledger.reserve(key='log7-upgrade',user_id=uid,provider='groq',model=settings.groq_model,amount='1',event_id=identity)
    ledger.mark_dispatched('log7-upgrade');ledger.mark_sent('log7-upgrade');ledger.finalize('log7-upgrade',Decimal('.00000500'))


def main(mode,target):
    if mode=='snapshot':
        seed_operational();target.write_text(json.dumps(snapshot(),indent=2));return
    before=json.loads(target.read_text())
    if mode=='upgrade':
        init_database();init_database()
        from app.core.migrations import MIGRATIONS,run_migrations
        with engine.begin() as connection:
            run_migrations(connection);run_migrations(connection)
            assert connection.scalar(text('SELECT count(*) FROM schema_migrations'))==len(MIGRATIONS)
        for table in ('generation_runs','ai_usage_events','activity_events'):
            with engine.connect() as connection:assert connection.scalar(text(f'SELECT count(*) FROM {table} WHERE diagnostic_correlation_id IS NOT NULL'))==0
    assert snapshot(before)==before, 'Historical operational rows or financial receipts changed'
    print(json.dumps({'mode':mode,'dialect':engine.dialect.name,'tables_preserved':len(before),'rows_preserved':sum(item['count'] for item in before.values()),'no_downgrade':True}))


if __name__=='__main__':
    args=argparse.ArgumentParser();args.add_argument('mode',choices=['snapshot','upgrade','rollback-read']);args.add_argument('state',type=Path);parsed=args.parse_args()
    main(parsed.mode,parsed.state)
