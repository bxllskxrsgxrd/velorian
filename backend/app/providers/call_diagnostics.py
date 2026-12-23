"""Passive clocks at existing admission/SDK boundaries. Never authorizes or settles money."""
import time
import asyncio
from functools import wraps
import httpx
from groq import APITimeoutError
from app.core import agent_diagnostics as diagnostic
from app.core.event_catalog import APP_ERROR_CODES


def clock():return time.perf_counter()


def error_code(error):
    try:
        if isinstance(error,(asyncio.CancelledError,GeneratorExit)):return None
        code=getattr(error,'code',None)
        if type(code) is str and code in APP_ERROR_CODES:return code
        if isinstance(error,(TimeoutError,httpx.TimeoutException,APITimeoutError)):return 'AI_TIMEOUT'
        from app.providers.chat_providers import _safe_ai_error
        code,_=_safe_ai_error(error)
        if code in APP_ERROR_CODES:return code
    except Exception:pass
    return 'AI_ERROR'


def passive(function):
    @wraps(function)
    def safe(*a,**k):
        try:return function(*a,**k)
        except Exception:return {} if function.__name__=='fields' else None
    return safe


class Attempt:
    def __init__(self,provider,model,purpose,attempt,event_id):
        self.identity=dict(provider=provider,model=model,purpose=purpose,attempt='full')
        if attempt in {'full','compact','initial','retry'}:self.identity['attempt']=attempt
        elif type(attempt) is str and attempt.startswith('retry-') and attempt[6:].isdigit():
            index=int(attempt[6:]);self.identity.update(attempt='initial' if index==0 else 'retry',retry_index=index)
        self.event_id=event_id;self.admission_started=clock();self.admission_ms=None
        self.provider_started=None;self.provider_ended=None;self.ttft_ms=None
        self.dispatch_state='not_started';self.code=None

    @passive
    def admission(self,permit,error=None):
        from app.providers.ai_budget import AIPolicyError
        self.admission_ms=(clock()-self.admission_started)*1000
        status='cancelled' if isinstance(error,(asyncio.CancelledError,GeneratorExit)) else 'denied' if isinstance(error,AIPolicyError) else 'error' if error else 'granted'
        diagnostic.emit('AI_ADMISSION_DECISION',status=status,
            error_code=error_code(error) if error else None,usage_event_id=self.event_id,**self.identity,
            admission_ms=self.admission_ms,budget_mode='unknown' if error else 'enforced' if permit is not None else 'isolated',
            reserved_units=getattr(permit,'reserved_units',None))

    @passive
    def start(self):
        self.provider_started=clock();self.dispatch_state='unconfirmed'
        diagnostic.emit('AI_CALL_STARTED',status='started',usage_event_id=self.event_id,**self.identity)

    @passive
    def confirmed(self,evidence):
        if self.dispatch_state=='confirmed':return
        self.dispatch_state='confirmed'
        diagnostic.emit('AI_PROVIDER_INTERACTION_CONFIRMED',usage_event_id=self.event_id,evidence=evidence,**self.identity)

    @passive
    def content(self,text):
        if self.ttft_ms is not None or not isinstance(text,str) or not text.strip():return
        self.ttft_ms=(clock()-self.provider_started)*1000
        diagnostic.emit('AI_FIRST_CONTENT',usage_event_id=self.event_id,ttft_ms=self.ttft_ms,**self.identity)

    @passive
    def terminal(self,status,error=None):
        if self.provider_ended is None:self.provider_ended=clock()
        if status=='error':self.code=error_code(error)
        if isinstance(getattr(error,'response',None),httpx.Response):self.confirmed('error_response')

    @passive
    def fields(self):
        return dict(admission_ms=self.admission_ms,ttft_ms=self.ttft_ms,dispatch_state=self.dispatch_state,
            provider_elapsed_ms=(self.provider_ended-self.provider_started)*1000 if self.provider_ended is not None and self.provider_started is not None else None,
            call_elapsed_ms=(clock()-self.provider_started)*1000 if self.provider_started is not None else None,
            **({'retry_index':self.identity['retry_index']} if 'retry_index' in self.identity else {}))

    @passive
    def completion_finished(self,status,result,usage):
        from app.providers.chat_providers import _finish_reason
        choices=getattr(result,'choices',None)
        raw,reason=_finish_reason(getattr(choices[0],'finish_reason',None),'groq') if choices else (None,'unknown')
        identity={k:v for k,v in self.identity.items() if k!='retry_index'}
        diagnostic.emit('AI_PROVIDER_ATTEMPT_FINISHED',status=status,error_code=self.code,usage_event_id=self.event_id,
            **identity,**self.fields(),finish_reason=reason,finish_reason_raw=raw,
            input_tokens=usage.get('input_tokens') if usage else None,output_tokens=usage.get('output_tokens') if usage else None,
            cached_tokens=usage.get('cached_tokens') if usage else None)

    @passive
    def stream_finished(self,status,usage,finish_reason,finish_raw,code=None):
        identity={k:v for k,v in self.identity.items() if k!='retry_index'}
        diagnostic.emit('AI_PROVIDER_ATTEMPT_FINISHED',status=status,error_code=code or self.code,usage_event_id=self.event_id,
            **identity,**self.fields(),finish_reason=finish_reason,finish_reason_raw=finish_raw,
            input_tokens=usage.get('input_tokens') if usage else None,output_tokens=usage.get('output_tokens') if usage else None,
            cached_tokens=usage.get('cached_tokens') if usage else None)


@passive
def usage_recorded(event_id,provider,model,purpose,task_type,input_tokens,output_tokens,cached_tokens,total_tokens,cost):
    from app.providers.ai_budget import money_units
    diagnostic.emit('AI_USAGE_RECORDED',usage_event_id=event_id,provider=provider,model=model,purpose=purpose,task_type=task_type,
        input_tokens=input_tokens,output_tokens=output_tokens,cached_tokens=cached_tokens,total_tokens=total_tokens,
        usage_state='unknown' if input_tokens is None and output_tokens is None else 'partial' if input_tokens is None or output_tokens is None else 'known',
        cost_state='unknown' if cost is None else 'known',cost_units=money_units(cost) if cost is not None else None)


@passive
def budget_finalized(permit,cost,error=None):
    from app.providers.ai_budget import money_units
    diagnostic.emit('AI_BUDGET_FINALIZATION',status='error' if error else 'success',
        error_code='AI_BUDGET_UNAVAILABLE' if error else None,provider=permit.provider,model=permit.model,
        cost_state='known' if cost is not None else 'unknown',actual_units=money_units(cost) if cost is not None else None,
        reserved_units=getattr(permit,'reserved_units',None),commit_ack='unconfirmed' if error else 'confirmed')
