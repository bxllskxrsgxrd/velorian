"""Finite labels only. Metrics failures never enter a logging sink."""
from prometheus_client import Counter, Gauge, Histogram, REGISTRY

SINKS = frozenset({"sql", "jsonl"})
REASONS = frozenset({"overflow", "closed", "invalid", "write_error", "unknown_commit", "drain_timeout"})


class WriterMetrics:
    def __init__(self, registry=REGISTRY):
        self.depth = Gauge("velorian_logging_queue_size", "Waiting events (excludes current batch)", ["sink"], registry=registry)
        self.capacity = Gauge("velorian_logging_queue_capacity", "Maximum waiting events", ["sink"], registry=registry)
        self.inflight = Gauge("velorian_logging_inflight", "Events owned by an active writer", ["sink"], registry=registry)
        self.state = Gauge("velorian_logging_writer_state", "0 stopped, 1 running, 2 draining", ["sink"], registry=registry)
        self.accepted = Counter("velorian_logging_accepted_total", "Accepted queue events", ["sink"], registry=registry)
        self.written = Counter("velorian_logging_written_total", "Confirmed physical inserts/writes", ["sink"], registry=registry)
        self.dropped = Counter("velorian_logging_dropped_total", "Rejected or unconfirmed events, not proof of absent commit", ["sink", "reason"], registry=registry)
        self.errors = Counter("velorian_logging_write_errors_total", "Writer failures", ["sink", "reason"], registry=registry)
        self.duration = Histogram("velorian_logging_write_seconds", "Physical batch write duration", ["sink"], registry=registry)
        self.batch = Histogram("velorian_logging_sql_batch_size", "Actual SQL batch size", buckets=(1, 5, 10, 25, 50, 100, 500), registry=registry)

    def call(self, metric, sink, operation, value, reason=None):
        if sink not in SINKS or (reason is not None and reason not in REASONS):
            return
        try:
            target = getattr(self, metric).labels(sink, reason) if reason else getattr(self, metric).labels(sink)
            getattr(target, operation)(value)
        except Exception:
            pass

    def observe_batch(self, size):
        try:
            self.batch.observe(size)
        except Exception:
            pass


METRICS = WriterMetrics()
