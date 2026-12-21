import asyncio
import os
import sys
from dataclasses import replace
from pathlib import Path
import pytest
from app.core.config import settings
from app.core.errors import AppError


def test_real_worker_supported_text_and_cleanup(tmp_path, monkeypatch):
    from app.documents import processing
    monkeypatch.setattr(processing.tempfile, 'tempdir', str(tmp_path))
    async def scenario():
        assert (await processing.process_file('ok.txt', 'text/plain', b'hello')).text == 'hello'
        with pytest.raises(AppError): await processing.process_file('bad.pdf', 'application/pdf', b'invalid')
        assert (await processing.process_file('next.txt', 'text/plain', b'next')).text == 'next'
    asyncio.run(scenario())
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize('outcome', ['timeout', 'cancel'])
def test_worker_is_killed_slot_held_and_temp_files_removed(tmp_path, monkeypatch, outcome):
    from app.documents import processing
    monkeypatch.setattr(processing.tempfile, 'tempdir', str(tmp_path))
    monkeypatch.setattr(processing, 'settings', replace(settings, file_processing_timeout_seconds=0.1))
    original = asyncio.create_subprocess_exec
    child = []
    async def spawn(*args, **kwargs):
        # A real non-cooperative subprocess, with no sleeping/timing assertions.
        proc = await original(sys.executable, '-c', 'import signal; signal.pause()', **kwargs)
        child.append(proc)
        return proc
    monkeypatch.setattr(processing.asyncio, 'create_subprocess_exec', spawn)
    async def scenario():
        task = asyncio.create_task(processing.process_file('wait.txt', 'text/plain', b'x'))
        while not child: await asyncio.sleep(0)
        with pytest.raises(AppError) as busy:
            await processing.process_file('second.txt', 'text/plain', b'x')
        assert busy.value.code == 'FILE_PROCESSING_BUSY'
        if outcome == 'cancel': task.cancel()
        with pytest.raises(asyncio.CancelledError if outcome == 'cancel' else AppError): await task
        assert child[0].returncode is not None
        with pytest.raises(ProcessLookupError): os.kill(child[0].pid, 0)
    asyncio.run(scenario())
    assert list(tmp_path.iterdir()) == []


def test_kb_extraction_does_not_hold_transaction_or_block_loop(authenticated_client, monkeypatch):
    from app.knowledge import knowledge
    from app.documents.file_processing import ExtractedFile
    from app.core.database import SessionLocal
    from sqlalchemy import event
    from app.core.database import engine
    from app.main import app
    from app.core.database import get_db
    sessions = []
    def tracked():
        with SessionLocal() as db:
            sessions.append(db)
            yield db
    async def extract(*args, **kwargs):
        assert sessions and all(not db.in_transaction() for db in sessions)
        await asyncio.sleep(0)
        return ExtractedFile('extracted', 'ready')
    monkeypatch.setattr(knowledge, 'process_file', extract)
    app.dependency_overrides[get_db] = tracked
    try:
        response = authenticated_client.post('/api/knowledge/files', files={'file': ('ok.txt', b'hello', 'text/plain')})
        assert response.status_code == 200
        item = response.json()['item']
        response = authenticated_client.put('/api/knowledge/' + item['id'] + '/file', files={'file': ('new.txt', b'new', 'text/plain')})
        assert response.status_code == 200
    finally:
        app.dependency_overrides.pop(get_db, None)


def test_real_ocr_timeout_terminates_tesseract_and_cleans_temp(tmp_path, monkeypatch):
    import io
    from PIL import Image
    from app.documents import processing
    binary = tmp_path / 'tesseract'
    marker = tmp_path / 'tesseract.pid'
    import shlex
    binary.write_text('#!/bin/sh\necho $$ > ' + shlex.quote(str(marker)) + '\nexec /bin/sleep 30\n')
    binary.chmod(0o700)
    monkeypatch.setenv('PATH', str(tmp_path) + os.pathsep + os.environ.get('PATH', ''))
    monkeypatch.setattr(processing.tempfile, 'tempdir', str(tmp_path))
    monkeypatch.setattr(processing, 'settings', replace(settings, ocr_timeout_seconds=1, file_processing_timeout_seconds=10))
    image = io.BytesIO(); Image.new('RGB', (1, 1)).save(image, format='PNG')
    with pytest.raises(AppError) as error:
        asyncio.run(processing.process_file('image.png', 'image/png', image.getvalue()))
    assert error.value.code == 'OCR_TIMEOUT'
    pid = int(marker.read_text())
    with pytest.raises(ProcessLookupError): os.kill(pid, 0)
    assert not list(tmp_path.glob('velorian-processing-*'))


def test_cancellation_kills_descendant_process_group(tmp_path, monkeypatch):
    from app.documents import processing
    read_fd, write_fd = os.pipe()
    marker = tmp_path / 'ready'
    original = asyncio.create_subprocess_exec
    code = ('import os, subprocess, sys, signal; from pathlib import Path; '
        'subprocess.Popen([sys.executable, "-c", "import signal; signal.pause()"], close_fds=False); '
        f'os.close({write_fd}); Path({str(marker)!r}).touch(); signal.pause()')
    async def spawn(*args, **kwargs):
        proc = await original(sys.executable, '-c', code, pass_fds=(write_fd,), **kwargs)
        os.close(write_fd)
        return proc
    monkeypatch.setattr(processing.asyncio, 'create_subprocess_exec', spawn)
    async def scenario():
        loop = asyncio.get_running_loop()
        eof = loop.create_future()
        def ready():
            if not eof.done(): eof.set_result(os.read(read_fd, 1))
        loop.add_reader(read_fd, ready)
        task = asyncio.create_task(processing.process_file('x.txt', '', b'x'))
        try:
            while not marker.exists(): await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError): await task
            assert await asyncio.wait_for(eof, 3) == b''
        finally:
            loop.remove_reader(read_fd)
            os.close(read_fd)
    asyncio.run(scenario())
