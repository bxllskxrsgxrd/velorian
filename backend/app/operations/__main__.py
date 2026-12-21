"""Offline CLI. Requires explicit targets and never reads a dotenv implicitly."""
import argparse
import asyncio
import json
import os
from pathlib import Path


def main(argv=None):
    os.umask(0o077)
    if os.environ.get('PYTHON_DOTENV_DISABLED') != '1':
        raise SystemExit('Set PYTHON_DOTENV_DISABLED=1 and explicit operator environment')
    from app.core.config import settings
    from app.operations import backup as bundle
    parser = argparse.ArgumentParser(prog='python -m app.operations')
    sub = parser.add_subparsers(dest='command', required=True)
    for command in ('backup', 'restore'):
        p = sub.add_parser(command)
        p.add_argument('--bundle', required=True, type=Path)
        p.add_argument('--pg-container', required=True)
        p.add_argument('--database', required=True)
        p.add_argument('--pg-user', required=True)
        p.add_argument('--app-revision', required=True)
        p.add_argument('--writers-stopped', action='store_true', required=True)
        p.add_argument('--report', required=True, type=Path)
    p = sub.add_parser('verify')
    p.add_argument('--bundle', required=True, type=Path)
    p.add_argument('--app-revision', required=True)
    p.add_argument('--report', required=True, type=Path)
    p = sub.add_parser('reconcile')
    p.add_argument('--report', type=Path, required=True)
    p = sub.add_parser('purge-user')
    p.add_argument('--user-id', required=True)
    p.add_argument('--writers-stopped', action='store_true', required=True)
    p.add_argument('--execute', action='store_true')
    p.add_argument('--report', type=Path, required=True)
    p = sub.add_parser('delete-user-object')
    p.add_argument('--user-id', required=True)
    p.add_argument('--key', required=True)
    p.add_argument('--writers-stopped', action='store_true', required=True)
    p.add_argument('--execute', action='store_true', required=True)
    p.add_argument('--report', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command in ('restore', 'purge-user', 'delete-user-object') and settings.ai_paid_calls_enabled:
            raise ValueError('AI must be explicitly disabled')
        if args.command in ('backup', 'restore'):
            if bundle.engine.dialect.name != 'postgresql' or bundle.engine.url.database != args.database:
                raise ValueError('Explicit PostgreSQL target mismatch')
            result = getattr(bundle, args.command)(args.bundle, container=args.pg_container,
                database=args.database, user=args.pg_user, revision=args.app_revision, writers_stopped=args.writers_stopped)
        elif args.command == 'verify':
            metadata = bundle.verify_bundle(args.bundle, args.app_revision)
            result = dict(verified=True, objects=len(metadata['objects']))
        elif args.command == 'reconcile':
            result = bundle.inventory()
            result['diagnostic_only'] = True
        elif args.command == 'purge-user':
            bundle.require_offline_database()
            from app.operations.user_data import purge_user
            result = purge_user(args.user_id, writers_stopped=args.writers_stopped, execute=args.execute)
        else:
            bundle.require_offline_database()
            from app.operations.user_data import delete_user_object
            storage = bundle.S3FileStorage()
            try:
                asyncio.run(delete_user_object(args.user_id, args.key, storage, writers_stopped=args.writers_stopped))
            finally:
                storage.client.close()
            result = dict(deleted=True)
        with args.report.open('x', encoding='utf-8') as output:
            json.dump(result, output, ensure_ascii=False, indent=2)
        print(json.dumps(dict(ok=True, command=args.command)))
        return 0
    except Exception as error:
        details = dict(ok=False, command=args.command, error_type=type(error).__name__)
        from botocore.exceptions import ClientError
        if isinstance(error, ClientError):
            import re
            code = str(error.response.get('Error', {}).get('Code', ''))
            if re.fullmatch(r'[A-Za-z0-9_]{1,64}', code): details['storage_error_code'] = code
            details['operation'] = error.operation_name
        print(json.dumps(details))
        return 1


if __name__ == '__main__':
    try:
        code = main()
    except Exception as error:
        print(json.dumps(dict(ok=False, error_type=type(error).__name__)))
        code = 1
    raise SystemExit(code)
