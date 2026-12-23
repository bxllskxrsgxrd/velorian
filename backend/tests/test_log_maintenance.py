import asyncio
import threading
from dataclasses import replace
from app.core.config import settings
from app.core.jsonl_telemetry import JsonlFile
from app.core.telemetry_writer import BoundedWriter


def test_idle_file_is_maintained_by_existing_writer_owner(tmp_path):
    file=JsonlFile(tmp_path/'events.jsonl',64,5)
    completed=threading.Event();owners=[]
    def maintain():
        file.maintain();owners.append(threading.get_ident());completed.set()
    writer=BoundedWriter('jsonl',capacity=2,batch_size=1,flush_interval=.01,consume=file.write,
        close=file.close,maintain=maintain,maintenance_interval=.01,interrupt=file.stop.set)
    async def run():
        writer.start()
        assert await asyncio.to_thread(completed.wait,1)
        assert writer.submit('synthetic') and await writer.flush(1)
        assert await writer.shutdown(1)
    asyncio.run(run())
    assert owners and set(owners)=={writer.thread.ident} and file.stop.is_set()


def test_sql_maintenance_cannot_overlap_or_block_event_loop(monkeypatch):
    from app.core import telemetry_maintenance as maintenance
    entered,release=threading.Event(),threading.Event();owners=[]
    def clean(*a,**k):owners.append(threading.get_ident());entered.set();release.wait(2)
    monkeypatch.setattr(maintenance,'clean_cycle',clean)
    config=replace(settings,observability_maintenance_interval_seconds=1)
    service=maintenance.RetentionService(object(),config)
    async def run():
        service.start();assert await asyncio.to_thread(entered.wait,1)
        service.start();await asyncio.sleep(.01)
        assert len(owners)==1
        assert not await service.shutdown(.01)
        assert service.thread.is_alive()
        release.set();assert await service.shutdown(1)
    try:asyncio.run(run())
    finally:release.set();service.thread.join(2)
