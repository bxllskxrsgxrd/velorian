"""Local HTTP body controls around the installed Groq SDK."""
import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4
import httpx
from groq import AsyncGroq
from app.providers import chat_providers


@asynccontextmanager
async def groq_transport(monkeypatch, user_id, conversation_id, *, mode='blocked', slow_close=False, close_error=None, reject_first=False):
    h=SimpleNamespace(waiting=asyncio.Event(), closing=asyncio.Event(), release=asyncio.Event(), closed=False, close_attempts=0, response=None, requests=0)
    if not slow_close: h.release.set()
    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            chunk={'id':'synthetic','object':'chat.completion.chunk','created':1,'model':'openai/gpt-oss-120b',
                'choices':[{'index':0,'delta':{'content':'partial'},'finish_reason':None}],
                'x_groq':{'usage':{'prompt_tokens':5,'completion_tokens':1}}}
            if mode!='before-first':
                if mode=='bad-chunk': chunk['choices'][0]['delta']=None
                yield ('data: '+json.dumps(chunk)+'\n\n').encode()
            if mode in ('blocked','before-first'):
                h.waiting.set();await asyncio.Event().wait()
            elif mode=='provider-error':yield b'data: {"error":{"message":"original provider failure"}}\n\n'
            elif mode=='io-error':raise OSError('original body failure')
            else:yield b'data: [DONE]\n\n'
        async def aclose(self):
            h.close_attempts+=1;h.closing.set();await h.release.wait()
            if close_error:raise close_error
            h.closed=True
    h.body=Body()
    async def handler(request):
        h.requests+=1
        if reject_first and h.requests==1:
            return httpx.Response(413,json={'error':{'message':'synthetic context rejection'}})
        h.response=httpx.Response(200,headers={'content-type':'text/event-stream'},stream=h.body)
        return h.response
    h.sdk=AsyncGroq(api_key='synthetic-key',base_url='https://provider.invalid',max_retries=0,http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(chat_providers,'client',h.sdk)
    providers=chat_providers._chat_providers()
    def deltas(wrapped=False):
        entry=chat_providers._stream_ai_deltas if wrapped else chat_providers._stream_groq_deltas
        return entry([{'role':'user','content':'synthetic response cleanup'}],user_id,conversation_id,False,
            providers.resolve_model('gpt-oss-120b'),providers=providers,task_type='chat',prompt_version='cleanup-regression',correlation_id=str(uuid4()))
    h.deltas=deltas
    try:yield h
    finally:
        h.release.set()
        await h.sdk.close()
