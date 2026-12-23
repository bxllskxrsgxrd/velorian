"""A bounded best-effort window, never a full log search or a raw-file API."""
import json
import os
import stat
from pathlib import Path
from app.core.event_contracts import MAX_EVENT_BYTES, parse_event
from app.generation.timeline_models import SourceInfo

MAX_FILES = 6
MAX_FILE_BYTES = 128 * 1024
MAX_LINES = 4096
MAX_MATCHES = 1024


def read_window(path: Path, backup_count: int, policy, include):
    info, matches = SourceInfo(), []
    count = min(MAX_FILES, max(0, backup_count) + 1)
    info.truncated = backup_count + 1 > MAX_FILES
    lines_left = MAX_LINES
    for suffix in range(count):
        candidate = path if suffix == 0 else Path(f"{path}.{suffix}")
        descriptor = None
        try:
            descriptor = os.open(candidate, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode):
                info.state = "partial"
                continue
            start = max(0, metadata.st_size - MAX_FILE_BYTES)
            data = os.pread(descriptor, MAX_FILE_BYTES, start)
            info.files_read += 1
            info.bytes_read += len(data)
            info.truncated |= start > 0
            if start and os.pread(descriptor, 1, start - 1) != b"\n":
                data = data.partition(b"\n")[2]
            if data and not data.endswith(b"\n"):
                data = data.rpartition(b"\n")[0]  # Concurrent/failed incomplete final append.
                info.state = "partial"
            for line in data.splitlines():
                if lines_left == 0:
                    info.truncated = True
                    break
                lines_left -= 1
                info.records_read += 1
                if not line or len(line) > MAX_EVENT_BYTES:
                    info.invalid_records += 1
                    continue
                try:
                    payload = json.loads(line)
                    if type(payload) is not dict:
                        raise ValueError("record")
                    if "schema_version" not in payload and "diagnostic" not in payload:
                        info.legacy_records += 1
                        continue
                    envelope = parse_event(payload.get("diagnostic", payload), policy=policy)
                    if "diagnostic" in payload and payload.get("event") != envelope.event_type:
                        raise ValueError("projection")
                    if include(envelope):
                        matches.append(envelope)
                except (ValueError, TypeError, RecursionError, UnicodeError):
                    info.invalid_records += 1
        except FileNotFoundError:
            pass  # An archive need not exist; a rename race cannot establish absence of history.
        except OSError:
            info.state = "partial"
        finally:
            if descriptor is not None:
                try:
                    os.close(descriptor)
                except OSError:
                    info.state = "partial"
        if lines_left == 0:
            info.truncated = True
            break
    if not info.files_read:
        info.state = "unavailable" if info.state == "partial" else "missing"
    if len(matches) > MAX_MATCHES:
        matches.sort(key=lambda event: (event.created_at, event.event_id))
        matches = matches[:MAX_MATCHES]
        info.truncated = True
    return matches, info
