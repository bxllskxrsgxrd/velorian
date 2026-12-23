#!/usr/bin/env python3
"""One-shot local operator probe. No credentials, remote delivery or automatic restart."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

# Executed only in the selected backend container. Output contains no users/keys/paths.
SNAPSHOT = '''
import json, shutil, time, urllib.request
from decimal import Decimal
from app.core.config import settings
from prometheus_client.parser import text_string_to_metric_families
try:
    ready = urllib.request.urlopen('http://127.0.0.1:8000/health/ready', timeout=5).status == 200
except Exception:
    ready = False
raw = urllib.request.urlopen('http://127.0.0.1:8000/metrics', timeout=5).read().decode()
samples = [s for f in text_string_to_metric_families(raw) for s in f.samples]
def value(name, **labels):
    return sum(s.value for s in samples if s.name == name and all(s.labels.get(k) == v for k,v in labels.items()))
limit = Decimal(settings.ai_app_daily_budget_usd)
grace = max(900,settings.observability_maintenance_interval_seconds*3)
process_start = value('process_start_time_seconds')
maintenance_stale = time.time()-process_start>grace and any(value('velorian_logging_maintenance_success_timestamp_seconds',stage=stage)<max(process_start,time.time()-grace) for stage in ('sql','jsonl'))
disks = [shutil.disk_usage(p) for p in ('/app/logs', '/tmp', '/app/recovery')]
print(json.dumps(dict(process_start=value('process_start_time_seconds'), ready=ready, hold=value('velorian_recovery_hold'),
    unknown=value('velorian_ai_reservations', state='unknown') + value('velorian_ai_budget_unknown'),
    budget_fraction=float(Decimal(str(value('velorian_ai_spent_units') + value('velorian_ai_reserved_units'))) / Decimal(100000000) / limit),
    disk_fraction=max(d.used/d.total for d in disks),
    memory_queued=value('velorian_active_operations', operation='memory_queued'),
    log_storage_state=value('velorian_logging_storage_state'),
    log_maintenance_stale=maintenance_stale,
    errors=value('velorian_technical_events_total', level='ERROR') + value('velorian_technical_events_total', level='WARNING') + value('velorian_logging_maintenance_errors_total') + value('velorian_logging_dropped_total'))))
'''


def assess(snapshot):
    checks = {
        'NOT_READY': not snapshot['ready'],
        'RECOVERY_HOLD': snapshot['hold'] > 0,
        'UNKNOWN_AI_COST': snapshot['unknown'] > 0,
        'AI_BUDGET': snapshot['budget_fraction'] >= .8,
        'DISK': snapshot['disk_fraction'] >= .8,
        'MEMORY_QUEUE': snapshot['memory_queued'] >= 24,
        'CPU': snapshot['cpu_percent'] >= 80,
        'RAM': snapshot['ram_percent'] >= 80,
        'NEW_ERRORS': snapshot.get('error_delta', 0) > 0,
        'CONTAINER_UNHEALTHY': snapshot.get('unhealthy', False),
        'LOG_QUOTA_WARNING': snapshot.get('log_storage_state',0)==1,
        'LOG_QUOTA_CRITICAL': snapshot.get('log_storage_state',0)>=2,
        'LOG_MAINTENANCE_STALE': snapshot.get('log_maintenance_stale',False),
    }
    return [name for name, active in checks.items() if active]


def notify(command, report):
    # The operator supplies a local executable backed by an already approved
    # private notification channel. No shell, credentials in argv or raw logs.
    subprocess.run([str(command)], input=json.dumps(report), text=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=10)


def main():
    os.umask(0o077)
    p = argparse.ArgumentParser()
    p.add_argument('--project', required=True)
    p.add_argument('--compose', type=Path, required=True)
    p.add_argument('--env-file', type=Path, required=True)
    p.add_argument('--override', type=Path, action='append', default=[])
    p.add_argument('--state', type=Path, required=True)
    p.add_argument('--notify', type=Path)
    args = p.parse_args()
    compose = ['docker', 'compose', '--env-file', str(args.env_file), '-p', args.project, '-f', str(args.compose)]
    for path in args.override: compose += ['-f', str(path)]
    def run(command):
        return subprocess.run(command, capture_output=True, text=True, timeout=15, check=True).stdout
    try:
        snapshot = json.loads(run(compose + ['exec', '-T', 'backend', 'python', '-c', SNAPSHOT]))
        containers = run(compose + ['ps', '-a', '-q']).split()
        states = json.loads(run(['docker', 'inspect', *containers]))
        snapshot['unhealthy'] = any(row['State']['Status'] != 'running' or
            row['State'].get('Health', {}).get('Status', 'healthy') != 'healthy' for row in states)
        running = [row['Id'] for row in states if row['State']['Status'] == 'running']
        stats = [json.loads(row) for row in run(['docker', 'stats', '--no-stream', '--format', '{{json .}}', *running]).splitlines()]
        snapshot['cpu_percent'] = max(float(row['CPUPerc'].strip('%')) for row in stats)
        snapshot['ram_percent'] = max(float(row['MemPerc'].strip('%')) for row in stats)
        host_disk = shutil.disk_usage(args.state.parent)
        snapshot['disk_fraction'] = max(snapshot['disk_fraction'], host_disk.used / host_disk.total)
        previous = json.loads(args.state.read_text()) if args.state.exists() else {}
        baseline = previous.get('errors', 0) if previous.get('process_start') == snapshot['process_start'] else 0
        snapshot['error_delta'] = max(0, snapshot['errors'] - baseline)
        alerts = assess(snapshot)
        report = {'alerts': alerts, 'snapshot': snapshot}
        if alerts and args.notify:
            notify(args.notify, report)
        temporary = args.state.with_suffix('.tmp')
        with temporary.open('x') as out: json.dump({'errors': snapshot['errors'], 'process_start': snapshot['process_start']}, out)
        temporary.replace(args.state)
        print(json.dumps(report), file=sys.stderr if alerts else sys.stdout)
        return int(bool(alerts))
    except Exception as error:
        report = {'alerts': ['PROBE_FAILED'], 'error_type': type(error).__name__}
        if args.notify:
            try: notify(args.notify, report)
            except Exception: report['notification_failed'] = True
        print(json.dumps(report), file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
