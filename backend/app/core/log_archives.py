"""Called only by the JSONL descriptor owner. Atomic gzip publication, bounded work."""
import gzip
import os
import time
from app.core.log_files import inventory, open_regular, unlink_regular


def compress(descriptor,base,name,metadata,*,quota_bytes,stop,timeout,progress=lambda size:None):
    temporary=base+'.compress.tmp';source=target=None
    try:
        try:os.stat(name+'.gz',dir_fd=descriptor,follow_symlinks=False)
        except FileNotFoundError:pass
        else:raise OSError('archive_destination_exists')
        source=open_regular(descriptor,name)
        if os.fstat(source).st_ino!=metadata.st_ino:raise OSError('changed_log_file')
        target=open_regular(descriptor,temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL)
        started=time.monotonic();copied=0
        with os.fdopen(target,'wb',closefd=False) as out:
            with gzip.GzipFile(filename='',mode='wb',fileobj=out,mtime=0) as zipped:
                while True:
                    if stop.is_set() or time.monotonic()-started>timeout:raise OSError('compression_interrupted')
                    chunk=os.read(source,64*1024)
                    if not chunk:break
                    copied+=len(chunk)
                    if copied>metadata.st_size:raise OSError('changed_log_file')
                    zipped.write(chunk)
                    progress(out.tell())
                    if out.tell()>quota_bytes:raise OSError('compression_quota')
            out.flush();progress(out.tell());os.utime(target,ns=(metadata.st_atime_ns,metadata.st_mtime_ns));os.fsync(target)
        if copied!=metadata.st_size:raise OSError('changed_log_file')
        os.rename(temporary,name+'.gz',src_dir_fd=descriptor,dst_dir_fd=descriptor)
        os.fsync(descriptor)
        unlink_regular(descriptor,name,metadata)
    finally:
        if source is not None:os.close(source)
        if target is not None:
            os.close(target)
            try:
                metadata=os.stat(temporary,dir_fd=descriptor,follow_symlinks=False)
                unlink_regular(descriptor,temporary,metadata)
            except FileNotFoundError:pass


def service(file,descriptor,*,required=0):
    remaining=file.max_operations
    items,complete=inventory(descriptor,file.path.name)
    if not complete:raise OSError('incomplete_log_inventory')
    cutoff=time.time()-file.retention_days*86400
    # One fixed temporary file can remain after a process crash; it is never a read source.
    for name,kind,metadata in items:
        if remaining and (kind=='temporary' or (kind in {'archive','gzip'} and metadata.st_mtime<cutoff)):
            unlink_regular(descriptor,name,metadata)
            remaining-=1
            if kind!='temporary':file.metrics.deleted.inc()
    items,_=inventory(descriptor,file.path.name)
    archives=sorted((item for item in items if item[1] in {'archive','gzip'}),key=lambda item:(item[2].st_mtime,item[0]))
    total=sum(item[2].st_size for item in items)
    while remaining and archives and (len(archives)>file.backup_count or total+required>file.quota_bytes):
        name,kind,metadata=archives.pop(0);unlink_regular(descriptor,name,metadata)
        remaining-=1
        total-=metadata.st_size;file.metrics.deleted.inc()
    # At most four archives per tick; bounded archive size, time, scratch space and one temp name.
    for name,kind,metadata in [item for item in archives if item[1]=='archive'][:min(4,remaining)]:
        if file.stop.is_set():break
        # Crash after atomic publication but before source unlink: keep both, do not overwrite
        # or claim verified equivalence. Normal retention/quota can expire either copy later.
        if any(item[0]==name+'.gz' for item in archives):continue
        if metadata.st_size>file.max_bytes or total+metadata.st_size+65536>file.quota_bytes:continue
        try:
            compress(descriptor,file.path.name,name,metadata,quota_bytes=file.quota_bytes-total,stop=file.stop,timeout=file.compression_timeout,
                progress=lambda size:file.metrics.storage(total+size,file.quota_bytes,file.warning,file.critical))
            file.metrics.compressed.inc()
            observed,complete=inventory(descriptor,file.path.name)
            if not complete:raise OSError('incomplete_log_inventory')
            total=sum(item[2].st_size for item in observed)
        except Exception:
            file.metrics.error('compression');raise
    items,complete=inventory(descriptor,file.path.name)
    if not complete:raise OSError('incomplete_log_inventory')
    total=sum(item[2].st_size for item in items)
    file.metrics.storage(total,file.quota_bytes,file.warning,file.critical)
    return total
