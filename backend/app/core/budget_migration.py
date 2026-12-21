"""Additive migration; run with all old writers stopped, before serving traffic."""
from datetime import datetime, time, timedelta, timezone
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.core.database import Base
from app.core.models import AIUsageEvent, AIBudgetReservation
from app.providers.ai_budget import lock_days, money_units


def create_ai_budgets(connection):
    for name in ('ai_budget_days', 'ai_budget_reservations'):
        Base.metadata.tables[name].create(connection, checkfirst=True)
    now = datetime.now(timezone.utc)
    start = datetime.combine(now.date(), time.min, tzinfo=timezone.utc)
    # Existing analytics are untouched. Deterministic receipts make reapplication safe.
    events = connection.execute(select(AIUsageEvent.id, AIUsageEvent.user_id,
        AIUsageEvent.estimated_cost_usd).where(AIUsageEvent.created_at >= start,
        AIUsageEvent.created_at < start + timedelta(days=1))).all()
    with Session(bind=connection, join_transaction_mode='rollback_only') as db:
        for event_id, user_id, cost in events:
            key = 'legacy:' + event_id
            if db.get(AIBudgetReservation, key) is not None or db.scalar(select(AIBudgetReservation.key).where(AIBudgetReservation.usage_event_id == event_id)) is not None:
                continue
            days = lock_days(db, start.date().isoformat(), user_id)
            actual = money_units(cost) if cost is not None else None
            for row in days:
                if actual is None:
                    row.blocked_unknown = True
                else:
                    row.spent_units += actual
            db.add(AIBudgetReservation(key=key, day=start.date().isoformat(), user_id=user_id,
                provider='legacy', model='legacy', purpose='legacy', attempt='legacy', usage_event_id=event_id, reserved_units=0, actual_units=actual,
                state='settled' if actual is not None else 'unknown'))
            db.flush()
        db.commit()
