"""Local parser worker. No database, credentials, user env, or paid AI calls."""
import json
import math
import resource
import sys
from dataclasses import asdict, replace
from pathlib import Path

from app.core.errors import AppError
from app.documents import file_processing


def main():
    root = Path(sys.argv[1])
    request = json.loads((root / 'request.json').read_text(encoding='utf-8'))
    file_processing.settings = replace(file_processing.settings, **request['limits'])
    limits = file_processing.settings
    # Linux production: cap parser address space as well as parent wall timeout.
    if sys.platform.startswith('linux'):
        memory = limits.file_worker_memory_mb * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
    cpu = math.ceil(limits.file_processing_timeout_seconds) + 1
    resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
    try:
        content = (root / 'input').read_bytes()
        extracted = file_processing.extract_text(request['name'], request['content_type'], content)
        data = asdict(extracted)
        if request['prepare_image'] and file_processing.is_image_file(request['name'], request['content_type']):
            data['data_url'] = file_processing.image_to_data_url(content)
    except AppError as error:
        data = {'error': asdict(error)}
    except Exception:
        data = {'error': dict(status_code=422, code='FILE_PROCESSING_FAILED', message='Документ повреждён или слишком сложен')}
    (root / 'result.json').write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')


if __name__ == '__main__':
    main()
