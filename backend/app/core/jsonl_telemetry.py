"""One physical owner for append, rotation, gzip, expiry and quota enforcement."""
import asyncio
import logging
import os
import threading
import time
from pathlib import Path
from uuid import uuid4
from app.core.telemetry_writer import BoundedWriter
from app.core.log_storage_metrics import METRICS
from app.core.log_files import directory, inventory, open_regular, regular
from app.core.log_archives import service


class JsonlFile:
    def __init__(self,path,max_bytes,backup_count,*,rotation_seconds=86400,retention_days=14,
                 quota_bytes=2*1024**3,warning=.75,critical=.9,metrics=METRICS,max_operations=32,compression_timeout=5):
        self.path,self.max_bytes,self.backup_count=Path(path),max_bytes,backup_count
        self.rotation_seconds,self.retention_days=rotation_seconds,retention_days
        self.quota_bytes,self.warning,self.critical=quota_bytes,warning,critical
        self.metrics=metrics;self.stop=threading.Event()
        self.max_operations,self.compression_timeout=max_operations,compression_timeout
        self.descriptor=self.directory_fd=None;self.owner=None;self._bytes=0;self._broken=False

    def _ensure(self):
        if self.owner is None:self.owner=threading.get_ident()
        if self.owner!=threading.get_ident():raise OSError('jsonl_owner')
        if self.directory_fd is None:
            self._directory=directory(self.path,create=True);self.directory_fd=self._directory.__enter__()
        if self.descriptor is None:
            self.descriptor=open_regular(self.directory_fd,self.path.name,os.O_WRONLY|os.O_APPEND|os.O_CREAT)
            items,complete=inventory(self.directory_fd,self.path.name)
            if not complete:
                os.close(self.descriptor);self.descriptor=None
                raise OSError('incomplete_log_inventory')
            self._bytes=sum(item[2].st_size for item in items)
        current=os.stat(self.path.name,dir_fd=self.directory_fd,follow_symlinks=False)
        if not regular(current) or (current.st_dev,current.st_ino)!=(os.fstat(self.descriptor).st_dev,os.fstat(self.descriptor).st_ino):
            raise OSError('changed_log_file')

    def _rotate(self):
        name=self.path.name+f'.r-{time.time_ns():020d}-{uuid4().hex}'
        os.rename(self.path.name,name,src_dir_fd=self.directory_fd,dst_dir_fd=self.directory_fd)
        os.close(self.descriptor);self.descriptor=None
        self.descriptor=open_regular(self.directory_fd,self.path.name,os.O_WRONLY|os.O_APPEND|os.O_CREAT|os.O_EXCL)

    def maintain(self,*,required=0):
        started=time.monotonic()
        try:
            self._ensure();metadata=os.fstat(self.descriptor)
            if metadata.st_size and (metadata.st_size>self.max_bytes or time.time()//self.rotation_seconds!=metadata.st_mtime//self.rotation_seconds):self._rotate()
            self._bytes=service(self,self.directory_fd,required=required)
            if not self.stop.is_set():self.metrics.success.labels('jsonl').set(time.time())
        except Exception:
            self.metrics.error('cleanup');raise
        finally:self.metrics.duration.labels('jsonl').observe(time.monotonic()-started)

    def write(self,batch):
        self._ensure()
        for snapshot in batch:
            data=(snapshot+'\n').encode('utf-8');metadata=os.fstat(self.descriptor)
            if len(data)>self.max_bytes or self._broken:raise OSError('jsonl_write_failed')
            if metadata.st_size and (metadata.st_size+len(data)>self.max_bytes or time.time()//self.rotation_seconds!=metadata.st_mtime//self.rotation_seconds):
                try:self._rotate()
                except OSError:self.metrics.error('rotation');raise
                self.maintain(required=len(data))
            if self._bytes+len(data)>self.quota_bytes:
                self.maintain(required=len(data))
                if self._bytes+len(data)>self.quota_bytes:raise OSError('jsonl_write_failed')
            offset=os.lseek(self.descriptor,0,os.SEEK_END)
            try:
                if os.write(self.descriptor,data)!=len(data):raise OSError('partial_write')
            except OSError:
                try:os.ftruncate(self.descriptor,offset)
                except OSError:self._broken=True
                raise OSError('jsonl_write_failed') from None
            self._bytes+=len(data)
            self.metrics.storage(self._bytes,self.quota_bytes,self.warning,self.critical)
        return len(batch)

    def close(self):
        if self.owner is not None and self.owner!=threading.get_ident():return
        if self.descriptor is not None:os.close(self.descriptor);self.descriptor=None
        if self.directory_fd is not None:self._directory.__exit__(None,None,None);self.directory_fd=None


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
