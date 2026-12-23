"""One admission boundary for every external paid attempt; never for usage logging alone."""
import asyncio
import hashlib
import json
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from functools import partial

from app.core.config import settings
from app.core.database import engine
from app.core.observability import estimate_ai_cost_usd
from app.providers.ai_budget import AIPolicyError, BudgetLedger, money_units
from app.core.diagnostic_context import diagnostic_completion
from app.providers import call_diagnostics

_denied_event = ContextVar('ai_denied_usage_event', default=None)


def consume_denied_event(event_id):
    if event_id and _denied_event.get() == event_id:
        _denied_event.set(None)
        return True
    return False


async def budget_db(call):
    # The thread retains ownership until commit/rollback, even during cancellation.
    task = asyncio.create_task(asyncio.to_thread(call))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await asyncio.shield(task)
        finally:
            raise


@dataclass(frozen=True)
class PaidPermit:
    ledger: BudgetLedger
    key: str
    provider: str
    model: str
    pricing: dict
    reserved_units: int | None = None


async def begin(*, options, user_id, correlation_id, purpose, event_id, provider='groq', attempt='full'):
    try:
        if settings.recovery_hold_active:
            raise AIPolicyError(503, 'AI_RECOVERY_HOLD', 'AI запрещён до сверки расходов после восстановления')
        if not settings.ai_paid_calls_enabled:
            raise AIPolicyError(503, 'AI_PAID_CALLS_DISABLED', 'Новые обращения к AI отключены оператором')
        try:
            settings.validate_ai_controls()
        except RuntimeError as error:
            raise AIPolicyError(503, 'AI_BUDGET_CONFIGURATION_INVALID', 'Бюджет AI не настроен') from error
        if not settings.is_production and settings.ai_user_daily_budget_usd is None and settings.ai_app_daily_budget_usd is None:
            return None  # Isolated development/test compatibility only.
        if not user_id or not correlation_id:
            raise AIPolicyError(503, 'AI_BUDGET_IDENTITY_REQUIRED', 'Не определён владелец AI-операции')
        if options.get('tools'):
            raise AIPolicyError(503, 'AI_PRICING_UNAVAILABLE', 'Стоимость внешних инструментов AI не настроена')
        output_limit = options.get('max_completion_tokens', options.get('max_output_tokens', settings.max_output_tokens))
        model = options['model']
        try:
            pricing = json.loads(settings.ai_pricing_json, parse_float=Decimal)
            rates = pricing[provider][model]
            for name in ('input_per_million_usd', 'output_per_million_usd'):
                rate = Decimal(str(rates[name]))
                if not rate.is_finite() or rate < 0:
                    raise ValueError('Invalid rate')
            cached = rates.get('cached_input_per_million_usd')
            if cached is not None and (not Decimal(str(cached)).is_finite() or Decimal(str(cached)) < 0):
                raise ValueError('Invalid cached rate')
            amount = ((Decimal(settings.max_input_tokens) * Decimal(str(rates['input_per_million_usd']))
                + Decimal(output_limit) * Decimal(str(rates['output_per_million_usd']))) / Decimal(1000000)).quantize(Decimal('0.00000001'), rounding=ROUND_CEILING)
            if amount <= 0:
                raise ValueError('Zero reserve cannot cover uncertain spend')
            reserved_units = money_units(amount)
        except (KeyError, TypeError, ValueError, InvalidOperation) as error:
            raise AIPolicyError(503, 'AI_PRICING_UNAVAILABLE', 'Стоимость выбранной AI-модели неизвестна') from error
        # Logical input distinguishes fragments/files, while a changed model,
        # timeout, or token limit after restart must never replay the same attempt.
        logical_input = options.get('messages', options.get('contents'))
        identity = json.dumps([user_id, correlation_id, purpose, attempt, logical_input],
            sort_keys=True, ensure_ascii=False, default=str)
        key = hashlib.sha256(identity.encode()).hexdigest()
        ledger = BudgetLedger(engine, user_limit=settings.ai_user_daily_budget_usd, app_limit=settings.ai_app_daily_budget_usd)
        claimed = await budget_db(partial(ledger.reserve, key=key, user_id=user_id,
            provider=provider, model=model, amount=amount, purpose=purpose, attempt=attempt, event_id=event_id))
        if not claimed:
            raise AIPolicyError(409, 'AI_ATTEMPT_ALREADY_CLAIMED', 'Эта попытка AI уже обработана; повторная отправка запрещена')
        await budget_db(partial(ledger.mark_dispatched, key))
        return PaidPermit(ledger, key, provider, model, pricing, reserved_units)
    except AIPolicyError:
        _denied_event.set(event_id)
        raise
    except Exception as error:
        _denied_event.set(event_id)
        raise AIPolicyError(503, 'AI_BUDGET_UNAVAILABLE', 'Не удалось надёжно зарезервировать бюджет AI') from error


async def finish(permit, usage):
    if permit is None:
        return
    cost = None
    if usage and all(isinstance(usage.get(key), int) and usage[key] >= 0 for key in ('input_tokens', 'output_tokens')):
        cost = estimate_ai_cost_usd(provider=permit.provider, model=permit.model,
            input_tokens=usage['input_tokens'], output_tokens=usage['output_tokens'],
            cached_tokens=usage.get('cached_tokens'), pricing=permit.pricing)
    try:await budget_db(partial(permit.ledger.finalize, permit.key, cost))
    except BaseException as error:
        call_diagnostics.budget_finalized(permit,cost,error);raise
    call_diagnostics.budget_finalized(permit,cost)


async def admitted(*,options,user_id,correlation_id,purpose,event_id,provider='groq',attempt='full'):
    observation=call_diagnostics.Attempt(provider,options.get('model'),purpose,attempt,event_id)
    try:
        permit=await begin(options=options,user_id=user_id,correlation_id=correlation_id,purpose=purpose,
            event_id=event_id,provider=provider,attempt=attempt)
    except BaseException as error:
        observation.admission(None,error);raise
    observation.admission(permit)
    return permit,observation


@diagnostic_completion
async def completion(create, options, *, user_id, correlation_id, purpose, event_id, attempt='full'):
    from app.providers.ai_usage import _normalize_ai_usage
    permit, observation = await admitted(options=options, user_id=user_id, correlation_id=correlation_id,
        purpose=purpose, event_id=event_id, attempt=attempt)
    usage = None
    result = None
    status = 'error'
    observation.start()
    try:
        result = await create(**options)
        if result is not None:observation.confirmed('sdk_result')
        observation.terminal('success')
        if permit is not None:
            await budget_db(partial(permit.ledger.mark_sent, permit.key))
        usage = _normalize_ai_usage(result)
        status = 'success'
        return result
    except BaseException as error:
        status = 'cancelled' if isinstance(error,(asyncio.CancelledError,GeneratorExit)) else 'error'
        observation.terminal(status,error)
        raise
    finally:
        try:await finish(permit, usage)
        finally:observation.completion_finished(status,result,usage)
