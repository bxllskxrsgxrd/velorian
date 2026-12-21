"""One bounded, killable document subprocess per admission; no waiting queue."""
import asyncio
import json
import os
import signal
import sys
import tempfile
import threading
from dataclasses import fields
from pathlib import Path

from app.core.config import settings
from app.core.errors import AppError
from app.documents.io_tasks import run_blocking, drain_task
from app.documents.file_processing import ExtractedFile, validate_file_name

_lock = threading.Lock()
_active = 0


async def _stop(process):
    # Even an exited group leader may have a running Tesseract child.
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    await process.wait()


async def process_file(file_name, content_type, content, *, prepare_image=False):
    global _active
    name = validate_file_name(file_name)
    if len(content) > settings.max_file_size:
        raise AppError(413, 'FILE_SIZE_LIMIT_EXCEEDED', 'Превышен допустимый размер файла')
    settings.validate_file_limits()
    with _lock:
        if _active >= settings.file_processing_concurrency:
            raise AppError(429, 'FILE_PROCESSING_BUSY', 'Обработчик файлов занят; повторите загрузку позже')
        _active += 1
    deadline = asyncio.get_running_loop().time() + settings.file_processing_timeout_seconds
    process = None
    launch = None
    try:
        with tempfile.TemporaryDirectory(prefix='velorian-processing-') as directory:
            root = Path(directory)
            limits = {field.name: getattr(settings, field.name) for field in fields(settings)
                if field.name.startswith(('max_pdf_', 'max_docx_', 'max_image_', 'max_extracted_', 'file_worker_', 'file_processing_', 'ocr_'))}
            request = dict(name=name, content_type=content_type, limits=limits, prepare_image=prepare_image)
            def write_input():
                (root / 'input').write_bytes(content)
                (root / 'request.json').write_text(json.dumps(request), encoding='utf-8')
            await run_blocking(write_input)
            env = {'PATH': os.environ.get('PATH', ''), 'PYTHON_DOTENV_DISABLED': '1',
                'PYTHONPATH': str(Path(__file__).resolve().parents[2]), 'TMPDIR': directory,
                'OMP_THREAD_LIMIT': '1', 'OMP_NUM_THREADS': '1'}
            if os.environ.get('TESSDATA_PREFIX'):
                env['TESSDATA_PREFIX'] = os.environ['TESSDATA_PREFIX']
            launch = asyncio.create_task(asyncio.create_subprocess_exec(sys.executable,
                '-m', 'app.documents.processing_worker', directory, env=env,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True))
            try:
                process = await asyncio.wait_for(asyncio.shield(launch), max(0, deadline - asyncio.get_running_loop().time()))
                await asyncio.wait_for(process.wait(), max(0, deadline - asyncio.get_running_loop().time()))
                result_path = root / 'result.json'
                if process.returncode != 0 or not result_path.exists():
                    raise AppError(422, 'FILE_PROCESSING_FAILED', 'Документ не может быть обработан в допустимых ресурсах')
                def read_result():
                    if result_path.stat().st_size > settings.max_extracted_text_chars * 6 + 5_000_000:
                        raise AppError(413, 'EXTRACTED_TEXT_LIMIT_EXCEEDED', 'Превышен допустимый объём результата')
                    return json.loads(result_path.read_text(encoding='utf-8'))
                result = await run_blocking(read_result)
                if asyncio.get_running_loop().time() > deadline:
                    raise TimeoutError()
                if 'error' in result:
                    raise AppError(**result['error'])
                return ExtractedFile(**result)
            except TimeoutError:
                raise AppError(504, 'FILE_PROCESSING_TIMEOUT', 'Превышено время обработки файла; разделите документ') from None
            finally:
                cancelled = False
                if process is None and launch is not None:
                    try:
                        process = await drain_task(launch)
                    except asyncio.CancelledError:
                        cancelled = True
                        process = launch.result()
                if process is not None:
                    cleanup = asyncio.create_task(_stop(process))
                    try:
                        await drain_task(cleanup)
                    except asyncio.CancelledError:
                        cancelled = True
                if cancelled:
                    raise asyncio.CancelledError()
    finally:
        with _lock:
            _active -= 1
