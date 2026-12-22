"""Synthetic reservation fixture; uses the unchanged production budget policy."""
from datetime import datetime,timezone
from decimal import Decimal
from sqlalchemy import select
from app.core.config import settings
from app.core.database import SessionLocal,engine
from app.core.models import User,AIBudgetDay
from app.providers.ai_budget import BudgetLedger
with SessionLocal() as db:
    user=db.scalar(select(User).where(User.login=='alpha14'))
    day=datetime.now(timezone.utc).date().isoformat()
    row=db.get(AIBudgetDay,(day,'user:'+user.id))
    used=(row.spent_units+row.reserved_units) if row else 0
    user_id=user.id
remaining=Decimal(settings.ai_user_daily_budget_usd)-Decimal(used)/Decimal(100000000)
if remaining>0:
    BudgetLedger(engine,user_limit=settings.ai_user_daily_budget_usd,app_limit=settings.ai_app_daily_budget_usd).reserve(
        key='acceptance-budget-fixture',user_id=user_id,provider='mock',model='mock',amount=remaining)
print('Synthetic user budget fully reserved; no provider dispatch')
