"""Final LOG.7 checks at policy boundaries using only synthetic temporary files."""
from prometheus_client import CollectorRegistry
from app.core.jsonl_telemetry import JsonlFile
from app.core.log_storage_metrics import StorageMetrics


def test_real_storage_thresholds_and_quota_recovery_preserve_active_file(tmp_path):
    metrics=StorageMetrics(CollectorRegistry())
    path=tmp_path/'events.jsonl'
    file=JsonlFile(path,1000,1,quota_bytes=1000,metrics=metrics)
    try:
        file.write(['a'*748])
        assert metrics.state._value.get()==0
        file.write(['b'])
        assert metrics.state._value.get()==1 and metrics.fraction._value.get()==.751
        file.write(['c'*149])
        assert metrics.state._value.get()==2 and path.stat().st_size==901
        file.write(['d'*200])
        assert path.is_file() and path.read_bytes()==b'd'*200+b'\n'
        assert metrics.state._value.get()==0 and metrics.deleted._value.get()==1
    finally:file.close()
