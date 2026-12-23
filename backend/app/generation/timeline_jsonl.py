"""Bounded best-effort windows of active, legacy and compressed owned log files."""
import gzip
import io
import json
import os
import zlib
from pathlib import Path
from app.core.event_contracts import MAX_EVENT_BYTES, parse_event
from app.core.log_files import directory, inventory, open_regular
from app.generation.timeline_models import SourceInfo

MAX_FILES=6
MAX_FILE_BYTES=128*1024
MAX_LINES=4096
MAX_MATCHES=1024


def _read_chunks(path,backup_count):
    info=SourceInfo();chunks=[]
    try:
        with directory(path) as parent:
            items,complete=inventory(parent,path.name)
            if not complete:info.state='partial'
            archives=sorted((item for item in items if item[1] in {'archive','gzip'}),key=lambda item:(item[2].st_mtime,item[0]),reverse=True)
            limit=min(MAX_FILES,max(0,backup_count)+1)
            candidates=[path.name]+[item[0] for item in archives[:limit-1]]
            info.truncated=not complete or len(archives)>limit-1 or backup_count+1>MAX_FILES
            for name in candidates:
                descriptor=None
                try:
                    descriptor=open_regular(parent,name);metadata=os.fstat(descriptor)
                    start=0
                    if name.endswith('.gz'):
                        compressed=os.pread(descriptor,MAX_FILE_BYTES,0)
                        info.truncated |= metadata.st_size>len(compressed)
                        with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as zipped:data=zipped.read(MAX_FILE_BYTES+1)
                        info.truncated |= len(data)>MAX_FILE_BYTES
                        data=data[:MAX_FILE_BYTES]
                    else:
                        start=max(0,metadata.st_size-MAX_FILE_BYTES)
                        data=os.pread(descriptor,MAX_FILE_BYTES,start)
                        info.truncated |= start>0
                        if start and os.pread(descriptor,1,start-1)!=b'\n':data=data.partition(b'\n')[2]
                    info.files_read+=1;info.bytes_read+=len(data)
                    if data and not data.endswith(b'\n'):
                        data=data.rpartition(b'\n')[0];info.state='partial'
                    chunks.append(data)
                except FileNotFoundError:
                    if any(item[0]==name for item in items):info.state='partial'
                except (OSError,EOFError,ValueError,zlib.error):info.state='partial'
                finally:
                    if descriptor is not None:os.close(descriptor)
    except FileNotFoundError:info.state='missing'
    except OSError:info.state='unavailable'
    if not info.files_read:
        info.state='unavailable' if info.state=='partial' else 'missing' if info.state=='available' else info.state
    return chunks,info


def read_window(path:Path,backup_count:int,policy,include):
    chunks,info=_read_chunks(path,backup_count);matches=[];lines_left=MAX_LINES
    for data in chunks:
        for line in data.splitlines():
            if lines_left==0:info.truncated=True;break
            lines_left-=1;info.records_read+=1
            if not line or len(line)>MAX_EVENT_BYTES:info.invalid_records+=1;continue
            try:
                payload=json.loads(line)
                if type(payload) is not dict:raise ValueError('record')
                if 'schema_version' not in payload and 'diagnostic' not in payload:info.legacy_records+=1;continue
                envelope=parse_event(payload.get('diagnostic',payload),policy=policy)
                if 'diagnostic' in payload and payload.get('event')!=envelope.event_type:raise ValueError('projection')
                if include(envelope):matches.append(envelope)
            except (ValueError,TypeError,RecursionError,UnicodeError):info.invalid_records+=1
        if lines_left==0:break
    if len(matches)>MAX_MATCHES:
        matches.sort(key=lambda event:(event.created_at,event.event_id));matches=matches[:MAX_MATCHES];info.truncated=True
    return matches,info
