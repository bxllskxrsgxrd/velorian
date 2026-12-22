"""Additive LOG.2.1 schema shared with ORM; no historical link inference."""
import re
from sqlalchemy import CheckConstraint, DateTime, Index, SmallInteger, String, Text, inspect, text
from sqlalchemy.schema import CreateColumn

FIELDS = {
    'generation_runs': {'diagnostic_correlation_id': String(36), 'origin_request_id': String(36), 'origin_instance_id': String(36)},
    'ai_usage_events': {'diagnostic_correlation_id': String(36), 'request_id': String(36), 'generation_run_id': String(36)},
    'activity_events': {'diagnostic_correlation_id': String(36), 'request_id': String(36), 'generation_run_id': String(36),
        'diagnostic_schema_version': SmallInteger(), 'diagnostic_envelope': Text(), 'recorded_at': DateTime(timezone=True)},
}
INDEXES = {
    'generation_runs': [('ix_generation_runs_diagnostic_root', ['diagnostic_correlation_id'])],
    **{table: [(f'ix_{table}_diagnostic_root_created', ['diagnostic_correlation_id', 'created_at', 'id']),
               (f'ix_{table}_diagnostic_run_created', ['generation_run_id', 'created_at', 'id'])]
       for table in ('ai_usage_events', 'activity_events')},
}


def checks(table, name):
    prefix = f'ck_{table}_{name}'
    if name.endswith('_id'):
        return [(prefix, f'{name} IS NULL OR length({name}) = 36', None)]
    if name == 'diagnostic_schema_version':
        return [(prefix, f'{name} IS NULL OR {name} = 1', None)]
    if name == 'diagnostic_envelope':
        return [(prefix + '_sqlite', f'{name} IS NULL OR length(CAST({name} AS BLOB)) <= 8192', 'sqlite'),
                (prefix + '_postgresql', f'{name} IS NULL OR octet_length({name}) <= 8192', 'postgresql')]
    return []


def configure_table(table, *, fields=FIELDS, indexes=INDEXES):
    for name in fields[table.name]:
        for constraint, expression, dialect in checks(table.name, name):
            check = CheckConstraint(expression, name=constraint)
            if dialect: check.ddl_if(dialect=dialect)
            table.append_constraint(check)
    for name, columns in indexes[table.name]:
        Index(name, *(table.c[column] for column in columns))


def _normalize(value):
    return re.sub(r'[\s"()]+', '', value).lower().replace('::text', '')


def migrate_diagnostics(connection, *, fields=FIELDS, indexes=INDEXES):
    from app.core.database import Base
    dialect = connection.dialect.name
    if dialect not in ('sqlite', 'postgresql'): raise RuntimeError('Unsupported diagnostic schema dialect')
    for table, table_fields in fields.items():
        columns = {c['name']: c for c in inspect(connection).get_columns(table)}
        for name, kind in table_fields.items():
            expected = Base.metadata.tables[table].c[name]
            if name in columns:
                existing = columns[name]
                actual_type = existing['type'].compile(dialect=connection.dialect)
                if actual_type != kind.compile(dialect=connection.dialect) or not existing['nullable'] or existing.get('default') is not None or existing.get('computed') or existing.get('identity'):
                    raise RuntimeError('Incompatible diagnostic column: ' + table + '.' + name)
            else:
                column = str(CreateColumn(expected).compile(dialect=connection.dialect))
                for constraint, expression, vendor in checks(table, name):
                    if vendor is None or vendor == dialect:
                        column += f' CONSTRAINT {constraint} CHECK ({expression})'
                connection.execute(text(f'ALTER TABLE {table} ADD COLUMN {column}'))
            found = {c['name']: c['sqltext'] for c in inspect(connection).get_check_constraints(table)}
            for constraint, expression, vendor in checks(table, name):
                if vendor is None or vendor == dialect:
                    if constraint not in found or _normalize(found[constraint]) != _normalize(expression):
                        raise RuntimeError('Incompatible diagnostic constraint: ' + constraint)
        existing_indexes = {i['name']: i for i in inspect(connection).get_indexes(table)}
        for name, columns in indexes[table]:
            if name in existing_indexes:
                existing = existing_indexes[name]
                if existing['column_names'] != columns or existing['unique'] or any(existing.get('dialect_options', {}).values()):
                    raise RuntimeError('Incompatible diagnostic index: ' + name)
            else:
                next(i for i in Base.metadata.tables[table].indexes if i.name == name).create(connection)
