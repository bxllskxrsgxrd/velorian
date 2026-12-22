"""Read-only financial/resource verification inside the synthetic backend."""
import json
from datetime import datetime,timezone
from pathlib import Path
import urllib.request
from sqlalchemy import select
from app.core.database import SessionLocal
from app.core.models import AIBudgetDay,AIBudgetReservation
from app.core.config import settings
with SessionLocal() as db:
    rows=[list(r) for r in db.execute(select(AIBudgetDay.day,AIBudgetDay.subject,AIBudgetDay.spent_units,AIBudgetDay.reserved_units).order_by(AIBudgetDay.day,AIBudgetDay.subject))]
    states=[list(r) for r in db.execute(select(AIBudgetReservation.key,AIBudgetReservation.state,AIBudgetReservation.reserved_units,AIBudgetReservation.actual_units).order_by(AIBudgetReservation.key))]
    day=datetime.now(timezone.utc).date().isoformat()
    app=next(r for r in rows if r[0]==day and r[1]=='app')
    users=[r for r in rows if r[0]==day and r[1].startswith('user:')]
    assert app[2]==sum(r[2] for r in users) and app[3]==sum(r[3] for r in users)
    assert all(r[2]>=0 and r[3]>=0 for r in rows)
    assert any(r[1]=='unknown' and r[2]>0 for r in states)
metrics=urllib.request.urlopen('http://127.0.0.1:8000/metrics').read().decode()
for line in metrics.splitlines():
    if line.startswith('velorian_active_operations{'):assert float(line.split()[-1])==0,line
assert not list(Path('/tmp').glob('velorian-processing-*'))
print(json.dumps(dict(budgets=rows,reservations=states,ai_enabled=settings.ai_paid_calls_enabled,
    hold=settings.recovery_hold_active,logical_operations=0,temporary_directories=0)))
