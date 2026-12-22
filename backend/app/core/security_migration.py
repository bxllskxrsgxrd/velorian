"""LOG.2.2: one durable security store, canonical role audit stays separate."""
import re
from sqlalchemy import String, SmallInteger, CheckConstraint, Index, inspect, text
from app.core.diagnostic_migration import configure_table, migrate_diagnostics, _normalize

ROLE_FIELDS = {'role_change_audits': {'diagnostic_correlation_id': String(36), 'request_id': String(36),
    'instance_id': String(36), 'diagnostic_schema_version': SmallInteger()}}
ROLE_INDEXES = {'role_change_audits': [('ix_role_change_audits_diagnostic_root', ['diagnostic_correlation_id', 'created_at', 'id'])]}


def configure_security_tables(role, security):
    from app.core.event_catalog import SECURITY_TYPES
    configure_table(role, fields=ROLE_FIELDS, indexes=ROLE_INDEXES)
    for name in ('id', 'actor_user_id', 'subject_user_id', 'diagnostic_correlation_id', 'request_id', 'instance_id'):
        security.append_constraint(CheckConstraint(f'{name} IS NULL OR length({name}) = 36', name=f'ck_security_{name}'))
    for name, expression in {
        'version': 'schema_version = 1',
        'actor': "actor_type IN ('user','agent','system','operator','anonymous')",
        'status': "status IN ('success','denied')",
        'type': 'event_type IN (' + ','.join("'" + v + "'" for v in sorted(SECURITY_TYPES)) + ')',
    }.items(): security.append_constraint(CheckConstraint(expression, name='ck_security_' + name))
    security.append_constraint(CheckConstraint('length(CAST(envelope AS BLOB)) <= 8192', name='ck_security_envelope_sqlite').ddl_if(dialect='sqlite'))
    security.append_constraint(CheckConstraint('octet_length(envelope) <= 8192', name='ck_security_envelope_postgresql').ddl_if(dialect='postgresql'))
    for label, columns in [('created', ['created_at','id']), ('type_created', ['event_type','created_at','id']),
            ('actor_created', ['actor_user_id','created_at','id']), ('subject_created', ['subject_user_id','created_at','id']),
            ('root_created', ['diagnostic_correlation_id','created_at','id'])]:
        Index('ix_security_' + label, *(security.c[c] for c in columns))


def _check_sql(value):
    value = re.sub(r'::(?:text|character varying)(?:\[\])?', '', value, flags=re.I)
    value = _normalize(value)
    return value.replace('=anyarray[', 'in').replace(']', '')


def migrate_security(connection):
    from app.core.database import Base
    table = Base.metadata.tables['security_audit_events']
    table.create(connection, checkfirst=True)
    inspector = inspect(connection)
    columns = {c['name']: c for c in inspector.get_columns(table.name)}
    if set(columns) != set(table.c.keys()): raise RuntimeError('Incompatible security audit columns')
    for column in table.c:
        old = columns[column.name]
        if old['type'].compile(dialect=connection.dialect) != column.type.compile(dialect=connection.dialect) or old['nullable'] != column.nullable or old.get('default') is not None or old.get('computed') or old.get('identity'):
            raise RuntimeError('Incompatible security audit column')
    if inspector.get_pk_constraint(table.name)['constrained_columns'] != ['id']:
        raise RuntimeError('Incompatible security audit primary key')
    found = {c['name']: c['sqltext'] for c in inspector.get_check_constraints(table.name)}
    for constraint in table.constraints:
        if not isinstance(constraint, CheckConstraint): continue
        if constraint.name.endswith('_sqlite') and connection.dialect.name != 'sqlite': continue
        if constraint.name.endswith('_postgresql') and connection.dialect.name != 'postgresql': continue
        if constraint.name not in found or _check_sql(found[constraint.name]) != _check_sql(str(constraint.sqltext)):
            raise RuntimeError('Incompatible security audit check')
    indexes = {i['name']: i for i in inspector.get_indexes(table.name)}
    for index in table.indexes:
        if index.name in indexes:
            old = indexes[index.name]
            if old['column_names'] != [c.name for c in index.columns] or old['unique'] or any(old.get('dialect_options', {}).values()):
                raise RuntimeError('Incompatible security audit index')
        else: index.create(connection)
    migrate_diagnostics(connection, fields=ROLE_FIELDS, indexes=ROLE_INDEXES)
