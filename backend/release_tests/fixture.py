"""PR.6.1 mock transport only; never included in the release image."""
import asyncio
import json
import re
from app.core.database import engine
from types import SimpleNamespace as N
from prometheus_client import Counter, Gauge
from app.main import app
from app.providers import chat_providers

CALLS = Counter('acceptance_mock_calls_total', 'Synthetic provider attempts', ['kind'])
ACTIVE = Gauge('acceptance_mock_active', 'Synthetic transport inflight')
Gauge('acceptance_db_checked_out', 'Observed main pool checked out').set_function(engine.pool.checkedout)
Gauge('acceptance_db_overflow', 'Observed main pool overflow').set_function(engine.pool.overflow)

class Stream:
    def __init__(self, mode, context):
        self.mode, self.index, self.closed = mode, 0, False
        self.memory = ' '.join(sorted(set(re.findall(r'Private project fact [0-9]{2}|Global synthetic language', context)))) if 'MEMORY_PROBE' in mode else ''
        ACTIVE.inc()
    def __aiter__(self): return self
    async def __anext__(self):
        if self.index == 12:
            self.index += 1
            return N(choices=[],usage=N(prompt_tokens=20,completion_tokens=30))
        if self.index > 12: await self.aclose(); raise StopAsyncIteration
        await asyncio.sleep(.2 if 'slow-mock' not in self.mode else 1)
        self.index += 1
        if 'fault-mock' in self.mode and self.index == 3: raise OSError('synthetic provider disconnect')
        return N(usage=None, choices=[N(delta=N(content=self.memory+' Mock fragment '+str(self.index)+' '),finish_reason='stop' if self.index==12 else None)])
    async def aclose(self):
        if not self.closed: self.closed=True; ACTIVE.dec()

class Completions:
    async def create(self, **kw):
        CALLS.labels('stream' if kw.get('stream') else 'auxiliary').inc()
        messages=kw.get('messages',[])
        prompt=' '.join(str(m.get('content','')) for m in messages if m.get('role')=='user')
        if kw.get('stream'): return Stream(prompt,str(messages))
        ACTIVE.inc()
        try:
            await asyncio.sleep(2 if 'Extract durable structured memory' in str(messages) else .25)
            # Empty valid extraction patch; Memory itself is not bypassed.
            text=json.dumps({'project': {},'preferences': {'language':'Русский'},'decisions': []}) if 'memory' in str(messages).lower() else 'Synthetic Alpha'
            return N(usage=N(prompt_tokens=10,completion_tokens=5),choices=[N(message=N(content=text),finish_reason='stop')])
        finally: ACTIVE.dec()

chat_providers.client=N(chat=N(completions=Completions()))

# Inject latency only at the synthetic SDK boundary; underlying S3 stays real.
from pathlib import Path
import time
from app.documents.storage import S3FileStorage
_storage_init=S3FileStorage.__init__
def delayed_storage_init(self):
    _storage_init(self)
    original=self.client.get_object
    def get_object(**kwargs):
        if Path('/tmp/release-slow-s3').exists(): time.sleep(.5)
        return original(**kwargs)
    self.client.get_object=get_object
S3FileStorage.__init__=delayed_storage_init
