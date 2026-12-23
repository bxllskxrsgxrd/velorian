"""A bounded immutable-string mailbox and one physical owner; no per-event tasks/callbacks."""
import asyncio
import queue
import threading
import time
from collections.abc import Callable

from app.core.telemetry_metrics import METRICS, SINKS


class WriteFailure(Exception):
    def __init__(self, reason="write_error", *, written=0, failed=None):
        self.reason = reason if reason in {"write_error", "unknown_commit", "invalid"} else "write_error"
        self.written, self.failed = written, failed
        super().__init__(self.reason)


class BoundedWriter:
    def __init__(self, sink: str, *, capacity: int, batch_size: int, flush_interval: float,
                 consume: Callable[[list[str]], int], close: Callable[[], None] = lambda: None, metrics=METRICS,
                 maintain=None, maintenance_interval=300, interrupt=lambda:None):
        if sink not in SINKS or capacity < 1 or not 1 <= batch_size <= capacity or flush_interval <= 0:
            raise ValueError("writer_configuration")
        self.sink, self.capacity = sink, capacity
        self.batch_size, self.flush_interval = batch_size, flush_interval
        self.consume, self.close_resource, self.metrics = consume, close, metrics
        if maintenance_interval<=0:raise ValueError('maintenance_interval')
        self.maintain,self.maintenance_interval,self.interrupt=maintain,maintenance_interval,interrupt
        self._queue = queue.Queue(maxsize=capacity)
        self._lock = threading.Condition(threading.RLock())
        self._wake = threading.Event()
        self._accepting = False
        self._stopping = False
        self._expired = False
        self._accepted = self._finished = self._flush_target = 0
        self.thread = threading.Thread(target=self._run, name=f"velorian-logging-{sink}", daemon=True)
        self._metric("capacity", "set", capacity)

    def _metric(self, name, operation, value, reason=None):
        try:
            self.metrics.call(name, self.sink, operation, value, reason)
        except Exception:
            pass

    @property
    def alive(self):
        return self.thread.is_alive()

    @property
    def depth(self):
        return self._queue.qsize()

    def start(self):
        with self._lock:
            if self.thread.ident is not None or self._stopping:
                return
            self._accepting = True
            self.thread.start()
            self._metric("state", "set", 1)

    def submit(self, snapshot: str) -> bool:
        try:
            valid = type(snapshot) is str and len(snapshot) <= 8192 and len(snapshot.encode("utf-8")) <= 8192
        except UnicodeError:
            valid = False
        if not valid:
            self._metric("dropped", "inc", 1, "invalid")
            return False
        with self._lock:
            if not self._accepting:
                self._metric("dropped", "inc", 1, "closed")
                return False
            try:
                self._queue.put_nowait(snapshot)
            except queue.Full:
                self._metric("dropped", "inc", 1, "overflow")
                return False
            self._accepted += 1
            self._metric("accepted", "inc", 1)
            self._metric("depth", "set", self.depth)
            self._wake.set()
            return True

    def _take(self, batch):
        with self._lock:
            while len(batch) < self.batch_size and not self._expired:
                try:
                    batch.append(self._queue.get_nowait())
                except queue.Empty:
                    break
            self._metric("depth", "set", self.depth)
            self._metric("inflight", "set", len(batch))

    def _write(self, batch):
        started = time.monotonic()
        if self.sink == "sql":
            try:
                self.metrics.observe_batch(len(batch))
            except Exception:
                pass
        try:
            count = self.consume(batch)
            if type(count) is not int or not 0 <= count <= len(batch):
                raise WriteFailure()
            self._metric("written", "inc", count)
        except Exception as error:
            reason = error.reason if isinstance(error, WriteFailure) else "write_error"
            confirmed = error.written if isinstance(error, WriteFailure) else 0
            lost = error.failed if isinstance(error, WriteFailure) and error.failed is not None else len(batch) - confirmed
            self._metric("written", "inc", confirmed)
            self._metric("errors", "inc", 1, reason)
            self._metric("dropped", "inc", lost, reason)
        finally:
            self._metric("duration", "observe", time.monotonic() - started)
            self._metric("inflight", "set", 0)
            with self._lock:
                self._finished += len(batch)
                self._lock.notify_all()

    def _run(self):
        batch, due = [], None
        maintenance_due=time.monotonic()
        try:
            while True:
                self._wake.clear()
                if self.maintain is not None and not self._stopping and time.monotonic()>=maintenance_due:
                    try:self.maintain()
                    except Exception:self._metric('errors','inc',1,'write_error')
                    maintenance_due=time.monotonic()+self.maintenance_interval
                self._take(batch)
                if batch and due is None:
                    due = time.monotonic() + self.flush_interval
                if self._expired:
                    if batch:
                        self._metric("dropped", "inc", len(batch), "drain_timeout")
                        with self._lock:
                            self._finished += len(batch)
                    break
                if batch and (len(batch) == self.batch_size or self._stopping or
                              self._flush_target > self._finished or time.monotonic() >= due):
                    self._write(batch)
                    batch, due = [], None
                    continue
                if self._stopping and not batch and self.depth == 0:
                    break
                deadlines=[value for value in (due,maintenance_due if self.maintain is not None and not self._stopping else None) if value is not None]
                self._wake.wait(max(0,min(deadlines)-time.monotonic()) if deadlines else None)
        finally:
            try:
                self.close_resource()  # The physical owner alone closes its live resources.
            except Exception:
                self._metric("errors", "inc", 1, "write_error")
            with self._lock:
                self._accepting = False
                self._metric("state", "set", 0)
                self._metric("inflight", "set", 0)
                self._lock.notify_all()

    def _request_flush(self):
        with self._lock:
            self._flush_target = self._accepted
            self._wake.set()
            return self._flush_target

    async def flush(self, timeout: float) -> bool:
        target, deadline = self._request_flush(), time.monotonic() + timeout
        while self._finished < target:
            if time.monotonic() >= deadline or not self.alive:
                return False
            await asyncio.sleep(.002)
        return True  # Settled, not a promise that every event was successfully written.

    def flush_sync(self, timeout: float) -> bool:
        target, deadline = self._request_flush(), time.monotonic() + timeout
        with self._lock:
            while self._finished < target:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not self.alive:
                    return False
                self._lock.wait(remaining)
        return True

    def stop(self):
        try:self.interrupt()
        except Exception:pass
        with self._lock:
            self._accepting = False
            self._stopping = True
            self._metric("state", "set", 2 if self.alive else 0)
            self._wake.set()

    def discard_pending(self):
        with self._lock:
            self._expired = True
            count = 0
            while True:
                try:
                    self._queue.get_nowait()
                    count += 1
                except queue.Empty:
                    break
            self._finished += count
            self._metric("dropped", "inc", count, "drain_timeout")
            self._metric("depth", "set", 0)
            self._wake.set()

    async def shutdown(self, timeout: float) -> bool:
        self.stop()
        deadline = time.monotonic() + timeout
        while self.alive and time.monotonic() < deadline:
            await asyncio.sleep(.002)
        if self.alive:
            self.discard_pending()
            return False
        return True
