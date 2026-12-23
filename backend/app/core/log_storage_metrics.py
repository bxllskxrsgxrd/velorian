"""Finite maintenance labels; never emit logs about logger failures."""
from prometheus_client import Counter, Gauge, Histogram, REGISTRY


class StorageMetrics:
    def __init__(self,registry=REGISTRY):
        self.bytes=Gauge('velorian_logging_storage_bytes','Owned active, archives and compression temporary bytes',registry=registry)
        self.fraction=Gauge('velorian_logging_storage_quota_fraction','Observed bytes / configured soft quota',registry=registry)
        self.state=Gauge('velorian_logging_storage_state','0 normal, 1 warning, 2 critical',registry=registry)
        self.deleted=Counter('velorian_logging_archives_deleted_total','Deleted owned archives',registry=registry)
        self.compressed=Counter('velorian_logging_archives_compressed_total','Compressed owned archives',registry=registry)
        self.rows=Counter('velorian_logging_retention_deleted_total','Committed telemetry deletions',['category'],registry=registry)
        self.errors=Counter('velorian_logging_maintenance_errors_total','Maintenance failures',['operation'],registry=registry)
        self.duration=Histogram('velorian_logging_maintenance_seconds','Maintenance duration',['stage'],registry=registry)
        self.success=Gauge('velorian_logging_maintenance_success_timestamp_seconds','Last complete successful cycle',['stage'],registry=registry)

    def error(self,operation):
        try:
            if operation in {'sql','rotation','compression','cleanup','lifecycle'}:self.errors.labels(operation).inc()
        except Exception:pass

    def storage(self,total,quota,warning,critical):
        try:
            fraction=total/quota
            self.bytes.set(total);self.fraction.set(fraction)
            self.state.set(2 if fraction>=critical else 1 if fraction>=warning else 0)
        except Exception:pass


METRICS=StorageMetrics()
