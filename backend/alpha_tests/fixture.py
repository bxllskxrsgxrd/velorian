"""Isolated acceptance ONLY. Never included in the production image."""
import asyncio
from types import SimpleNamespace
from app.main import app
from app.providers import chat_providers

class Stream:
    def __init__(self): self.index = 0
    def __aiter__(self): return self
    async def __anext__(self):
        if self.index >= 200: raise StopAsyncIteration
        await asyncio.sleep(0.25)
        self.index += 1
        return SimpleNamespace(usage=None, choices=[SimpleNamespace(
            delta=SimpleNamespace(content='synthetic delta '), finish_reason=None)])
    async def aclose(self): pass

class Completions:
    async def create(self, **options):
        if options.get('stream'): return Stream()
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='Synthetic title'))],
            usage=SimpleNamespace(prompt_tokens=5, completion_tokens=5))

chat_providers.client = SimpleNamespace(chat=SimpleNamespace(completions=Completions()))

# Test-only network observation and deterministic heavy subprocess admission.
from fastapi import Request
from app.documents import processing
from pathlib import Path
import sys

@app.get('/api/acceptance/network')
async def network(request: Request):
    return {'scheme': request.url.scheme, 'client': request.client.host}

_original_launch = asyncio.create_subprocess_exec
async def slow_launch(*args, **kwargs):
    if 'app.documents.processing_worker' in args:
        directory = args[-1]
        if 'slow.txt' in (Path(directory)/'request.json').read_text():
            args = (sys.executable, '-c',
                "import subprocess,time,runpy,sys; subprocess.Popen(['sleep','60']); time.sleep(8); sys.argv=['worker',sys.argv[1]]; runpy.run_module('app.documents.processing_worker',run_name='__main__')", directory)
    return await _original_launch(*args, **kwargs)
processing.asyncio.create_subprocess_exec = slow_launch

from fastapi.responses import StreamingResponse
@app.get('/api/acceptance/ticks')
async def ticks():
    async def stream():
        while True:
            yield b'tick\n'
            await asyncio.sleep(.2)
    return StreamingResponse(stream(), media_type='application/x-ndjson')
