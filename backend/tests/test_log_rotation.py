import gzip
import json
import os
import time
from pathlib import Path
import pytest
from app.core.jsonl_telemetry import JsonlFile


def test_size_rotation_compresses_completed_file_and_keeps_active(tmp_path):
    path=tmp_path/'events.jsonl';file=JsonlFile(path,32,5)
    try:
        file.write(['{"a":"1234567890"}']*4)
        archives=list(tmp_path.glob('events.jsonl.*.gz'))
        assert archives and path.is_file() and path.stat().st_size<=32
        rows=[json.loads(line) for p in archives for line in gzip.decompress(p.read_bytes()).splitlines()]
        rows += [json.loads(line) for line in path.read_bytes().splitlines()]
        assert rows==[{'a':'1234567890'}]*4
    finally:file.close()


def test_timeline_reads_bounded_gzip_and_reports_truncated_history(tmp_path):
    from app.generation.timeline_jsonl import read_window,MAX_FILE_BYTES
    from app.core.observability import _event_policy
    path=tmp_path/'events.jsonl';path.write_text('')
    archive=tmp_path/('events.jsonl.r-'+'0'*20+'-'+'a'*32+'.gz')
    with gzip.open(archive,'wb') as out:out.write(b'{}\n'*(MAX_FILE_BYTES*2))
    rows,info=read_window(path,5,_event_policy(),lambda event:True)
    assert rows==[] and info.files_read==2 and info.truncated
    assert info.bytes_read<=MAX_FILE_BYTES*2 and info.records_read<=4096


def test_time_rotation_expiry_quota_and_foreign_files(tmp_path):
    path=tmp_path/'events.jsonl';outside=tmp_path/'foreign.txt';outside.write_text('keep')
    file=JsonlFile(path,64,5,rotation_seconds=10,retention_days=1,quota_bytes=1024*1024)
    try:
        file.write(['{"a":1}']);os.utime(path,(time.time()-20,time.time()-20))
        file.maintain()
        archive,=list(tmp_path.glob('events.jsonl.*.gz'))
        assert gzip.decompress(archive.read_bytes())==b'{"a":1}\n' and path.exists()
        os.utime(archive,(time.time()-90000,time.time()-90000));file.maintain()
        assert not archive.exists() and outside.read_text()=='keep'
    finally:file.close()


def test_symlink_active_file_is_never_written_or_removed(tmp_path):
    target=tmp_path/'outside';target.write_text('keep')
    path=tmp_path/'events.jsonl';path.symlink_to(target)
    file=JsonlFile(path,64,5)
    try:
        with pytest.raises(OSError):file.write(['secret'])
        assert target.read_text()=='keep' and path.is_symlink()
    finally:file.close()


def test_compression_failure_preserves_raw_archive_and_removes_temporary(tmp_path,monkeypatch):
    path=tmp_path/'events.jsonl';file=JsonlFile(path,32,5)
    file.write(['{"a":"1234567890"}'])
    def fail(*a,**k):raise OSError('synthetic compression failure')
    monkeypatch.setattr(gzip.GzipFile,'write',fail)
    try:
        with pytest.raises(OSError):file.write(['{"a":"1234567890"}'])
        raw,=[p for p in tmp_path.iterdir() if '.r-' in p.name]
        assert raw.read_bytes()==b'{"a":"1234567890"}\n'
        assert not list(tmp_path.glob('*.tmp')) and path.exists()
        monkeypatch.undo();file.maintain()
        zipped,=list(tmp_path.glob('*.gz'));assert gzip.decompress(zipped.read_bytes())==b'{"a":"1234567890"}\n'
    finally:file.close()


def test_quota_deletes_old_archives_and_never_active_or_foreign(tmp_path):
    path=tmp_path/'events.jsonl';file=JsonlFile(path,64,5,quota_bytes=96)
    foreign=tmp_path/'events.jsonl.backup';foreign.write_bytes(b'keep')
    try:
        for _ in range(10):file.write(['x'*30])
        file.maintain()
        assert sum(p.stat().st_size for p in tmp_path.iterdir() if p!=foreign)<=96
        assert path.read_text()==('x'*30+'\n')*2 and foreign.read_bytes()==b'keep'
    finally:file.close()


def test_reading_open_archive_survives_concurrent_rotation_and_unlink(tmp_path):
    import threading
    path=tmp_path/'events.jsonl';file=JsonlFile(path,32,5)
    try:
        file.write(['{"a":"1234567890"}']);descriptor=os.open(path,os.O_RDONLY)
        observed=[];ready=threading.Event();release=threading.Event()
        def read():
            ready.set();release.wait(1);observed.append(os.pread(descriptor,100,0));os.close(descriptor)
        reader=threading.Thread(target=read);reader.start();assert ready.wait(1)
        file.write(['{"a":"abcdefghij"}']);file.retention_days=0;file.maintain()
        release.set();reader.join(1)
        assert observed==[b'{"a":"1234567890"}\n']
    finally:file.close()


def test_compression_interruption_and_stale_temporary_preserve_source(tmp_path):
    import threading
    from app.core.log_archives import compress
    from app.core.log_files import directory
    path=tmp_path/'events.jsonl';name=path.name+'.r-'+'0'*20+'-'+'a'*32
    source=tmp_path/name;source.write_bytes(b'synthetic\n')
    stopped=threading.Event();stopped.set()
    with directory(path) as parent:
        with pytest.raises(OSError):compress(parent,path.name,name,source.stat(),quota_bytes=1000000,stop=stopped,timeout=5)
    assert source.read_bytes()==b'synthetic\n' and not list(tmp_path.glob('*.tmp'))
    temporary=tmp_path/(path.name+'.compress.tmp');temporary.write_text('interrupted')
    file=JsonlFile(path,64,5)
    try:
        file.maintain()
        assert not temporary.exists() and path.exists() and list(tmp_path.glob('*.gz'))
    finally:file.close()


def test_owned_name_symlink_and_hardlink_archives_are_never_deleted(tmp_path):
    outside=tmp_path/'outside';outside.write_bytes(b'keep')
    symlink=tmp_path/'events.jsonl.1';symlink.symlink_to(outside)
    hardlink=tmp_path/'events.jsonl.2';os.link(outside,hardlink)
    file=JsonlFile(tmp_path/'events.jsonl',64,5)
    try:
        with pytest.raises(OSError):file.maintain()
        assert outside.read_bytes()==b'keep' and symlink.is_symlink() and hardlink.exists()
    finally:file.close()


def test_shared_writable_directory_is_rejected_before_file_creation(tmp_path):
    shared=tmp_path/'shared';shared.mkdir(mode=0o777);shared.chmod(0o777)
    file=JsonlFile(shared/'events.jsonl',64,5)
    try:
        with pytest.raises(OSError):file.write(['synthetic'])
        assert not list(shared.iterdir())
    finally:file.close()


def test_corrupt_deflate_archive_is_partial_not_a_reader_exception(tmp_path):
    from app.generation.timeline_jsonl import read_window
    from app.core.observability import _event_policy
    path=tmp_path/'events.jsonl';path.write_text('')
    archive=tmp_path/(path.name+'.1.gz')
    archive.write_bytes(b'\x1f\x8b\x08\x00'+b'\x00'*6+b'\x07'+b'\x00'*20)
    rows,info=read_window(path,5,_event_policy(),lambda _:True)
    assert not rows and info.state=='partial'


def test_storage_gauge_includes_temporary_gzip_alongside_source(tmp_path,monkeypatch):
    from prometheus_client import CollectorRegistry
    from app.core.log_storage_metrics import StorageMetrics
    metrics=StorageMetrics(CollectorRegistry());observed=[];original=metrics.bytes.set
    def record(value):observed.append(value);original(value)
    monkeypatch.setattr(metrics.bytes,'set',record)
    file=JsonlFile(tmp_path/'events.jsonl',1000,5,metrics=metrics)
    try:
        file.write(['a'*999]);file.write(['b'])
        assert max(observed)>1000 and metrics.bytes._value.get()<1000
        assert len(gzip.decompress(next(tmp_path.glob('*.gz')).read_bytes()))==1000
    finally:file.close()


def test_restart_after_gzip_publication_keeps_both_copies_without_blocking_writer(tmp_path):
    path=tmp_path/'events.jsonl';source=tmp_path/'events.jsonl.1'
    source.write_bytes(b'{"a":1}\n')
    zipped=tmp_path/'events.jsonl.1.gz';zipped.write_bytes(gzip.compress(source.read_bytes()))
    file=JsonlFile(path,64,5)
    try:
        file.maintain();file.write(['{"b":2}'])
        assert path.read_bytes()==b'{"b":2}\n' and source.read_bytes()==gzip.decompress(zipped.read_bytes())
    finally:file.close()


def test_maintenance_rotates_preexisting_oversized_active_without_truncating_it(tmp_path):
    path=tmp_path/'events.jsonl';path.write_bytes(b'a'*100)
    file=JsonlFile(path,64,5)
    try:
        file.maintain()
        assert path.stat().st_size==0
        archive,=[p for p in tmp_path.iterdir() if '.r-' in p.name]
        assert archive.read_bytes()==b'a'*100
    finally:file.close()
