"""Short bounded transactions. Only classified telemetry and expiring security envelopes."""
import math
import time
from datetime import datetime, timedelta, timezone
from sqlalchemy import select, delete, text
from app.core.models import ActivityEvent, SecurityAuditEvent
from app.core.event_catalog import EVENT_REGISTRY
from app.core.log_storage_metrics import METRICS


def validate_settings(config):
    integers={'user_retention_days':36500,'agent_retention_days':36500,'security_retention_days':36500,
        'jsonl_retention_days':36500,'error_retention_days':36500,'ai_usage_retention_days':36500,
        'cleanup_batch_size':1000,'cleanup_max_batches':100,'log_max_bytes':1024**3,
        'log_quota_bytes':1024**4,'file_maintenance_operations':512}
    for key,maximum in integers.items():
        value=getattr(config,'observability_'+key)
        if type(value) is not int or not 1<=value<=maximum:raise ValueError('Invalid logging retention limit')
    if type(config.observability_log_backup_count) is not int or not 1<=config.observability_log_backup_count<=512:
        raise ValueError('Invalid archive limit')
    for key,low,high in [('maintenance_interval_seconds',1,86400),('log_rotation_seconds',1,31_536_000),('compression_timeout_seconds',.01,30)]:
        value=getattr(config,'observability_'+key)
        if type(value) not in (int,float) or not math.isfinite(value) or not low<=value<=high:raise ValueError('Invalid maintenance interval')
    warning,critical=config.observability_log_warning_fraction,config.observability_log_critical_fraction
    if any(type(v) not in (int,float) or not math.isfinite(v) for v in (warning,critical)) or not 0<warning<critical<=1:
        raise ValueError('Invalid log storage thresholds')
    if config.observability_log_quota_bytes<config.observability_log_max_bytes:raise ValueError('Quota smaller than active file')


def clean_cycle(engine,config,*,now=None,stop=None,metrics=METRICS):
    validate_settings(config)
    now=now or datetime.now(timezone.utc)
    if now.tzinfo is None or now.utcoffset() is None:raise ValueError('UTC-aware cutoff required')
    now=now.astimezone(timezone.utc);started=time.monotonic();counts={}
    # Unknown historical event types are retained; RoleChangeAudit/usage/ledger are not targets.
    targets=[]
    for category,days in [('user',config.observability_user_retention_days),('agent',config.observability_agent_retention_days),('security',config.observability_security_retention_days)]:
        types=tuple(name for name,spec in EVENT_REGISTRY.items() if spec.category==category and spec.guarantee!='critical_audit')
        if types:targets.append((category,ActivityEvent,(ActivityEvent.event_type.in_(types),),days))
    targets.append(('security',SecurityAuditEvent,(),config.observability_security_retention_days))
    try:
        # A finite batch budget per category prevents starvation of the security store.
        for category,model,filters,days in targets:
            for _ in range(config.observability_cleanup_max_batches):
                if stop is not None and stop.is_set():return counts
                cutoff=now-timedelta(days=days)
                with engine.begin() as connection:
                    if connection.dialect.name=='postgresql':
                        connection.execute(text("SET LOCAL statement_timeout = '2000ms'"))
                        connection.execute(text("SET LOCAL lock_timeout = '250ms'"))
                    query=select(model.id).where(model.created_at<cutoff,*filters).order_by(model.created_at,model.id).limit(config.observability_cleanup_batch_size)
                    if connection.dialect.name=='postgresql':query=query.with_for_update(skip_locked=True)
                    ids=list(connection.scalars(query))
                    count=connection.execute(delete(model).where(model.id.in_(ids),model.created_at<cutoff,*filters)).rowcount if ids else 0
                if not ids:break
                if count and count>0:
                    counts[category]=counts.get(category,0)+count
                    metrics.rows.labels(category).inc(count)
        if stop is None or not stop.is_set():metrics.success.labels('sql').set(time.time())
        return counts
    except Exception:
        metrics.error('sql');raise
    finally:metrics.duration.labels('sql').observe(time.monotonic()-started)
