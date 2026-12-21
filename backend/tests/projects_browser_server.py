"""Manual P.9 E2E server: temporary SQLite, mock AI, local network only."""
import sys, os, shutil, socket
from pathlib import Path
BACKEND = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BACKEND / 'tests'), str(BACKEND)]
import conftest
os.environ.update(COOKIE_SECURE='false', ALLOW_REGISTRATION='true', ENABLE_VISION='false')
# Guard every external network connection even if a test accidentally selects another provider.
_original_connect = socket.socket.connect
def local_connect(self, address):
    if isinstance(address, tuple) and address[0] not in ('127.0.0.1', 'localhost', '::1'):
        raise RuntimeError('P9 external network forbidden')
    return _original_connect(self, address)
socket.socket.connect = local_connect
from app.providers import chat_providers
from test_api import FakeGroq
from app.main import app
from app.core.database import engine
import uvicorn
chat_providers.client = FakeGroq()
chat_providers.gemini_client = None
try:
    uvicorn.run(app, host='127.0.0.1', port=8019, log_level='warning')
finally:
    engine.dispose()
    shutil.rmtree(conftest.TEST_DIR, ignore_errors=True)
