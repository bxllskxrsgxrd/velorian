"""LOG.5.2: extend exactly one closed CHECK, with transactional preservation."""
import re
from sqlalchemy import inspect, text
from app.core.event_catalog import LEGACY_SECURITY_TYPES, SECURITY_TYPES
from app.core.security_migration import _check_sql

TABLE = 'security_audit_events'


def _expression(types):
    return 'event_type IN (' + ','.join("'" + name + "'" for name in sorted(types)) + ')'


def _same_check(actual, expected):
    # Normalize SQL syntax, never the case-sensitive event vocabulary inside literals.
    return (actual is not None and _check_sql(actual) == _check_sql(expected)
            and re.findall(r"'[^']*'", actual) == re.findall(r"'[^']*'", expected))


def _sqlite_rebuild(connection, expression):
    # SQLite's legacy transaction mode does not BEGIN for DDL. Begin before any DDL so
    # failure/rollback restores the old table, rows, indexes and triggers atomically.
    if not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql('BEGIN IMMEDIATE')
    temporary = TABLE + '_log52_rebuild'
    if inspect(connection).has_table(temporary):
        raise RuntimeError('Incompatible export audit temporary table')
    for table in inspect(connection).get_table_names():
        if any(fk['referred_table'] == TABLE for fk in inspect(connection).get_foreign_keys(table)):
            raise RuntimeError('Incompatible export audit incoming reference')
    original = connection.scalar(text("SELECT sql FROM sqlite_master WHERE type='table' AND name=:name"), {'name': TABLE})
    extras = list(connection.scalars(text("SELECT sql FROM sqlite_master WHERE tbl_name=:name AND type IN ('index','trigger') AND sql IS NOT NULL"), {'name': TABLE}))
    pattern = r'CONSTRAINT\s+"?ck_security_type"?\s+CHECK\s*\(\s*"?event_type"?\s+IN\s*\([^)]*\)\s*\)'
    revised, count = re.subn(pattern, 'CONSTRAINT ck_security_type CHECK (' + expression + ')', original, flags=re.I)
    if count != 1: raise RuntimeError('Incompatible export audit CHECK definition')
    revised, count = re.subn(r'^CREATE TABLE\s+"?security_audit_events"?', 'CREATE TABLE ' + temporary, revised, count=1, flags=re.I)
    if count != 1: raise RuntimeError('Incompatible export audit table definition')
    quote = connection.dialect.identifier_preparer.quote
    columns = ','.join(quote(column['name']) for column in inspect(connection).get_columns(TABLE))
    connection.exec_driver_sql(revised)
    connection.exec_driver_sql(f'INSERT INTO {temporary} ({columns}) SELECT {columns} FROM {TABLE}')
    connection.exec_driver_sql(f'DROP TABLE {TABLE}')
    connection.exec_driver_sql(f'ALTER TABLE {temporary} RENAME TO {TABLE}')
    for sql in extras: connection.exec_driver_sql(sql)


def migrate_export_audit(connection):
    dialect = connection.dialect.name
    if dialect not in {'sqlite', 'postgresql'}: raise RuntimeError('Unsupported export audit dialect')
    if dialect == 'postgresql': connection.exec_driver_sql(f'LOCK TABLE {TABLE} IN ACCESS EXCLUSIVE MODE')
    # Acquire SQLite write ownership before inspecting a schema another migrator could change.
    if dialect == 'sqlite' and not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql('BEGIN IMMEDIATE')
    found = {row['name']: row['sqltext'] for row in inspect(connection).get_check_constraints(TABLE)}
    current, old, new = found.get('ck_security_type'), _expression(LEGACY_SECURITY_TYPES), _expression(SECURITY_TYPES)
    if _same_check(current, new): return
    if not _same_check(current, old):
        raise RuntimeError('Incompatible export audit type CHECK')
    if dialect == 'sqlite': _sqlite_rebuild(connection, new)
    else:
        connection.exec_driver_sql(f'ALTER TABLE {TABLE} DROP CONSTRAINT ck_security_type, ADD CONSTRAINT ck_security_type CHECK ({new})')
    checked = next(row['sqltext'] for row in inspect(connection).get_check_constraints(TABLE) if row['name'] == 'ck_security_type')
    if not _same_check(checked, new): raise RuntimeError('Incompatible migrated export audit CHECK')
