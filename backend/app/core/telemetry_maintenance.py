"""One fixed daemon SQL maintenance owner; no unbounded executor or per-cycle tasks."""
import asyncio
import threading
import time
from app.core.telemetry_retention import clean_cycle
from app.core.log_storage_metrics import METRICS


class RetentionService:
    def __init__(self,engine,settings):
        self.engine,self.settings=engine,settings
        self.stop=threading.Event()
        self.thread=threading.Thread(target=self._run,name='velorian-log-retention',daemon=True)

    def start(self):
        if self.thread.ident is None:self.thread.start()

    def _run(self):
        while not self.stop.is_set():
            try:clean_cycle(self.engine,self.settings,stop=self.stop)
            except Exception:pass  # clean_cycle counts the error; never recursively log it.
            if self.stop.wait(self.settings.observability_maintenance_interval_seconds):break

    async def shutdown(self,timeout):
        self.stop.set();deadline=time.monotonic()+timeout
        while self.thread.is_alive() and time.monotonic()<deadline:await asyncio.sleep(.002)
        if self.thread.is_alive():METRICS.error('lifecycle');return False
        return True


_service=None


def start_maintenance(engine,settings):
    global _service
    if _service is not None and _service.thread.is_alive():return
    _service=RetentionService(engine,settings);_service.start()


async def stop_maintenance(timeout):
    return await _service.shutdown(timeout) if _service is not None else True
