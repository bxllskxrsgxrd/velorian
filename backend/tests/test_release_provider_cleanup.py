"""PR.6.1 regression: an interrupted real SDK response must be closed."""
import asyncio
import json
from contextlib import suppress
import httpx
from groq import AsyncGroq
from app.providers import chat_providers


def test_cancelled_groq_response_releases_transport(authenticated_client, monkeypatch):
    user_id=authenticated_client.get('/api/auth/me').json()['user']['id']
    conversation=authenticated_client.post('/api/conversations',json={'title':'Cleanup probe'}).json()['conversation']['id']
    async def scenario():
        entered=asyncio.Event()
        class Body(httpx.AsyncByteStream):
            closed=False
            async def __aiter__(self):
                chunk={'id':'synthetic','object':'chat.completion.chunk','created':1,
                    'model':'openai/gpt-oss-120b','choices':[{'index':0,'delta':{'content':'partial'},'finish_reason':None}]}
                yield ('data: '+json.dumps(chunk)+'\n\n').encode()
                entered.set()
                await asyncio.Event().wait()
            async def aclose(self): self.closed=True
        body=Body()
        async def handler(request): return httpx.Response(200,headers={'content-type':'text/event-stream'},stream=body)
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
        sdk=AsyncGroq(api_key='synthetic-key',base_url='https://provider.invalid',http_client=client,max_retries=0)
        monkeypatch.setattr(chat_providers,'client',sdk)
        providers=chat_providers._chat_providers()
        async def worker():
            async for _ in chat_providers._stream_groq_deltas(
                [{'role':'user','content':'synthetic cleanup probe'}],user_id,conversation,False,
                providers.resolve_model('gpt-oss-120b'),providers=providers,task_type='chat',
                prompt_version='acceptance',correlation_id='cleanup-probe'):
                pass
        task=asyncio.create_task(worker())
        try:
            await asyncio.wait_for(entered.wait(),2)
            task.cancel()
            with suppress(asyncio.CancelledError):await task
            assert body.closed, 'Cancelled provider response remains open after the generation task exits'
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):await task
            await body.aclose()
            await sdk.close()
    authenticated_client.portal.call(scenario)
