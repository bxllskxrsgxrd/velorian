import importlib.util
from pathlib import Path


def load_monitor():
    path = Path(__file__).resolve().parents[2] / 'scripts' / 'alpha-check.py'
    assert path.is_file(), 'Operator checks must be runnable without an extra monitoring service'
    spec = importlib.util.spec_from_file_location('alpha_monitor', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_monitor_reports_dependency_budget_and_disk_incidents():
    module = load_monitor()
    alerts = module.assess({'ready': False, 'hold': 1, 'unknown': 1, 'budget_fraction': 1.1,
        'disk_fraction': .95, 'memory_queued': 32, 'cpu_percent': 95, 'ram_percent': 85})
    assert set(alerts) == {'NOT_READY', 'RECOVERY_HOLD', 'UNKNOWN_AI_COST', 'AI_BUDGET',
        'DISK', 'MEMORY_QUEUE', 'CPU', 'RAM'}


def test_monitor_accepts_healthy_snapshot():
    assert load_monitor().assess({'ready': True, 'hold': 0, 'unknown': 0,
        'budget_fraction': .2, 'disk_fraction': .2, 'memory_queued': 0,
        'cpu_percent': 2, 'ram_percent': 10}) == []


def test_monitor_reports_log_quota_and_stale_maintenance():
    alerts=load_monitor().assess({'ready':True,'hold':0,'unknown':0,'budget_fraction':0,'disk_fraction':0,
        'memory_queued':0,'cpu_percent':0,'ram_percent':0,'log_storage_state':2,'log_maintenance_stale':True})
    assert set(alerts)=={'LOG_QUOTA_CRITICAL','LOG_MAINTENANCE_STALE'}


def test_notification_hook_receives_only_safe_report(tmp_path):
    import json
    module = load_monitor()
    notify = getattr(module, 'notify', None)
    assert notify is not None, 'Alerts must reach a configured local operator hook'
    target = tmp_path / 'delivered.json'
    hook = tmp_path / 'notify'
    hook.write_text('#!/bin/sh\ncat > "' + str(target) + '"\n')
    hook.chmod(0o700)
    notify(hook, {'alerts': ['NOT_READY']})
    assert json.loads(target.read_text()) == {'alerts': ['NOT_READY']}
