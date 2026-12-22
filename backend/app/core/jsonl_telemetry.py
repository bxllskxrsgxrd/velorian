"""One file owner. Producers enqueue formatted, privacy-checked immutable strings only."""
import asyncio
import logging
import os
import threading
from logging.handlers import RotatingFileHandler

from app.core.telemetry_writer import BoundedWriter


class _QuietRotatingFileHandler(RotatingFileHandler):
    _broken = False

    def __init__(self, *args, **kwargs):
        self._owner_thread = threading.get_ident()
        super().__init__(*args, **kwargs)

    def flush(self):
        if threading.get_ident() == self._owner_thread:
            super().flush()

    def close(self):
        # logging.shutdown also visits weakly registered handlers. It must not close
        # this descriptor from the main thread while a timed-out OS write still owns it.
        if threading.get_ident() == self._owner_thread:
            super().close()

    def emit(self, record):
        if self._broken:
            raise OSError("jsonl_write_failed")
        if self.shouldRollover(record):
            self.doRollover()
        if self.stream is None:
            self.stream = self._open()
        # Reuse the size rotation/descriptor owner; one bounded UTF-8 append. Undo a
        # partial failed append before accepting the next record, without replaying it.
        descriptor = self.stream.fileno()
        offset = os.lseek(descriptor, 0, os.SEEK_END)
        data = (record.msg + "\n").encode("utf-8")
        try:
            if os.write(descriptor, data) != len(data):
                raise OSError("jsonl_partial_write")
        except OSError:
            try:
                os.ftruncate(descriptor, offset)
            except OSError:
                self._broken = True
            raise OSError("jsonl_write_failed") from None

    def handleError(self, record):
        # Never logging.handleError/stderr with the original payload or filesystem exception.
        raise OSError("jsonl_write_failed") from None


class JsonlFile:
    def __init__(self, path, max_bytes, backup_count):
        self.path, self.max_bytes, self.backup_count = path, max_bytes, backup_count
        self.handler = None

    def write(self, batch):
        if self.handler is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.handler = _QuietRotatingFileHandler(self.path, maxBytes=self.max_bytes,
                backupCount=self.backup_count, encoding="utf-8")
            self.handler.setFormatter(logging.Formatter("%(message)s"))
        for snapshot in batch:
            self.handler.emit(logging.LogRecord("velorian.observability", logging.INFO, "", 0, snapshot, (), None))
        return len(batch)

    def close(self):
        if self.handler is not None:
            self.handler.close()


class SnapshotQueueHandler(logging.Handler):
    def __init__(self, writer: BoundedWriter, formatter, timeout):
        super().__init__()
        self.writer, self.timeout = writer, timeout
        self.setFormatter(formatter)

    def emit(self, record):
        try:
            self.writer.submit(self.format(record))
        except Exception:
            self.writer._metric("dropped", "inc", 1, "invalid")

    def flush(self):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            self.writer.flush_sync(self.timeout)
        # Async callers use drain_observability_writes; never block their event loop here.

    def close(self):
        self.writer.stop()
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            if self.writer.thread.ident is not None:
                self.writer.thread.join(self.timeout)
        super().close()
