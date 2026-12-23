"""Durable admission ledger. Integers represent 10^-8 USD on both SQL dialects."""
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.core.models import AIBudgetDay, AIBudgetReservation, utc_now

class AIPolicyError(AppError):
    """Admission denied, without a provider attempt."""


SCALE = Decimal(100_000_000)
MAX_UNITS = 9_000_000_000_000_000_000


def money_units(value):
    value = Decimal(str(value))
    if not value.is_finite() or value < 0 or value * SCALE > MAX_UNITS:
        raise ValueError('Invalid monetary value')
    return int((value * SCALE).to_integral_value(rounding=ROUND_CEILING))


def lock_days(db, day, user_id):
    """Always app before user, for reserve, settlement, and legacy import."""
    insert = pg_insert if db.bind.dialect.name == 'postgresql' else sqlite_insert
    rows = []
    for subject in ['app'] + ([f'user:{user_id}'] if user_id else []):
        db.execute(insert(AIBudgetDay).values(day=day, subject=subject, spent_units=0,
            reserved_units=0, blocked_unknown=False).on_conflict_do_nothing())
        rows.append(db.scalar(select(AIBudgetDay).where(AIBudgetDay.day == day,
            AIBudgetDay.subject == subject).with_for_update()))
    return rows


class BudgetLedger:
    def __init__(self, engine, *, user_limit, app_limit):
        self.engine = engine
        self.user_limit = money_units(user_limit)
        self.app_limit = money_units(app_limit)

    @contextmanager
    def transaction(self):
        with Session(self.engine, expire_on_commit=False) as db:
            if self.engine.dialect.name == 'sqlite':
                db.connection().exec_driver_sql('BEGIN IMMEDIATE')
            with db:
                yield db
                db.commit()

    def reserve(self, *, key, user_id, provider, model, amount, now=None, purpose="unknown", attempt="full", event_id=None):
        units = money_units(amount)
        day = (now or utc_now()).astimezone(timezone.utc).date().isoformat()
        with self.transaction() as db:
            days = lock_days(db, day, user_id)
            if db.get(AIBudgetReservation, key) is not None:
                return False
            for row, limit, code in zip(days, [self.app_limit, self.user_limit],
                    ['AI_APP_BUDGET_EXHAUSTED', 'AI_USER_BUDGET_EXHAUSTED']):
                if row.blocked_unknown:
                    raise AIPolicyError(503, 'AI_BUDGET_HISTORY_UNKNOWN', 'Расходы AI за текущие сутки неизвестны')
                if row.spent_units + row.reserved_units + units > limit:
                    raise AIPolicyError(429, code, 'Доступный суточный бюджет AI исчерпан')
            for row in days:
                row.reserved_units += units
            db.add(AIBudgetReservation(key=key, day=day, user_id=user_id, provider=provider,
                model=model, reserved_units=units, state='reserved', purpose=purpose, attempt=attempt, usage_event_id=event_id))
        return True

    def mark_dispatched(self, key):
        # Commit before crossing the external boundary. A crash here is ambiguous,
        # never proof that the provider was not called.
        with self.transaction() as db:
            result = db.execute(update(AIBudgetReservation).where(AIBudgetReservation.key == key,
                AIBudgetReservation.state == 'reserved').values(state='dispatching', updated_at=utc_now()))
            if result.rowcount != 1:
                raise AIPolicyError(409, 'AI_ATTEMPT_ALREADY_CLAIMED', 'Попытка AI уже обработана')

    def mark_sent(self, key):
        """The provider returned a response/stream, confirming an external interaction."""
        with self.transaction() as db:
            result = db.execute(update(AIBudgetReservation).where(AIBudgetReservation.key == key,
                AIBudgetReservation.state == 'dispatching').values(state='sent', sent_at=utc_now(), updated_at=utc_now()))
            if result.rowcount != 1:
                raise AIPolicyError(409, 'AI_ATTEMPT_ALREADY_CLAIMED', 'Попытка AI уже обработана')

    def finalize(self, key, cost, *, confirmed_not_sent=False):
        with self.transaction() as db:
            info = db.get(AIBudgetReservation, key)
            if info is None:
                raise RuntimeError('Missing AI reservation')
            # Read metadata only, then acquire locks in exactly the admission order.
            days = lock_days(db, info.day, info.user_id)
            db.refresh(info, with_for_update=True)
            if info.state in ('settled', 'released'):
                return
            if cost is not None:
                actual = money_units(cost)
                for row in days:
                    row.reserved_units -= info.reserved_units
                    row.spent_units += actual
                info.actual_units, info.state = actual, 'settled'
            elif confirmed_not_sent and info.state == 'reserved':
                for row in days:
                    row.reserved_units -= info.reserved_units
                info.state = 'released'
            else:
                info.state = 'unknown'
            info.updated_at = utc_now()
            overrun = cost is not None and actual > info.reserved_units
        if overrun:
            from app.core.observability import log_technical_event
            log_technical_event('warning', 'AI_BUDGET_RESERVATION_EXCEEDED',
                usage_event_id=info.usage_event_id, actual_units=actual, reserved_units=info.reserved_units)
