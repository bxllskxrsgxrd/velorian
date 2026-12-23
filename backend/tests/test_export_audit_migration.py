"""The one LOG.5.2 CHECK migration, tested on disposable SQLite/PG schemas."""
import re
from uuid import uuid4

import pytest
from sqlalchemy import CheckConstraint, MetaData, inspect, text
from sqlalchemy.exc import IntegrityError

from app.core.models import SecurityAuditEvent
from app.core.event_catalog import SECURITY_TYPES
from test_diagnostic_storage import store

OLD = {'security.authentication', 'security.account_created', 'security.session_ended', 'security.access_denied',
       'security.csrf_rejected', 'security.owner_assigned', 'security.account_purged'}
NEW = 'security.diagnostics_export_prepared'


def historical(connection, allowed=OLD):
    table = SecurityAuditEvent.__table__.to_metadata(MetaData())
    # SQLAlchemy to_metadata does not retain conditional DDL on copied CHECKs.
    for constraint in table.constraints:
        if constraint.name and constraint.name.endswith('_sqlite'): constraint.ddl_if(dialect='sqlite')
        if constraint.name and constraint.name.endswith('_postgresql'): constraint.ddl_if(dialect='postgresql')
    check = next(c for c in table.constraints if isinstance(c, CheckConstraint) and c.name == 'ck_security_type')
    check.sqltext = text('event_type IN (' + ','.join("'" + name + "'" for name in sorted(allowed)) + ')')
    table.create(connection)
    connection.execute(text('CREATE INDEX export_test_index ON security_audit_events (status, id)'))
    if connection.dialect.name == 'sqlite':
        connection.execute(text("CREATE TRIGGER export_test_guard BEFORE UPDATE ON security_audit_events BEGIN SELECT RAISE(ABORT, 'immutable'); END"))


def insert(connection, kind, ident=None):
    connection.execute(text("INSERT INTO security_audit_events (id,event_type,schema_version,actor_type,status,created_at,envelope) "
        "VALUES (:id,:kind,1,'anonymous','success',CURRENT_TIMESTAMP,'{}')"), {'id': ident or str(uuid4()), 'kind': kind})


def test_migration_preserves_rows_constraints_indexes_and_is_idempotent(store):
    from app.core.export_audit_migration import migrate_export_audit
    with store.begin() as c:
        historical(c)
        for kind in sorted(OLD): insert(c, kind)
        before = list(c.execute(text('SELECT * FROM security_audit_events ORDER BY id')))
    with pytest.raises(IntegrityError):
        with store.begin() as c: insert(c, NEW)
    with store.begin() as c:
        migrate_export_audit(c)
        migrate_export_audit(c)
        assert list(c.execute(text('SELECT * FROM security_audit_events ORDER BY id'))) == before
        insert(c, NEW)
        for kind in sorted(OLD): insert(c, kind)
    with pytest.raises(IntegrityError):
        with store.begin() as c: insert(c, 'security.unapproved')
    with pytest.raises(IntegrityError):
        with store.begin() as c:
            c.execute(text("INSERT INTO security_audit_events (id,event_type,schema_version,actor_type,status,created_at,envelope) "
                "VALUES (:id,:kind,2,'anonymous','success',CURRENT_TIMESTAMP,'{}')"), {'id': str(uuid4()), 'kind': NEW})
    constraints = {row['name']: row['sqltext'] for row in inspect(store).get_check_constraints('security_audit_events')}
    assert set(re.findall(r"'([^']+)'", constraints['ck_security_type'])) == OLD | {NEW}
    assert any(row['name'] == 'export_test_index' for row in inspect(store).get_indexes('security_audit_events'))
    assert inspect(store).get_table_names() == ['security_audit_events']
    if store.dialect.name == 'sqlite':
        with store.connect() as c:
            assert c.scalar(text("SELECT count(*) FROM sqlite_master WHERE type='trigger' AND name='export_test_guard'")) == 1


def test_migration_fresh_schema_and_rejects_unexpected_check(store):
    from app.core.export_audit_migration import migrate_export_audit
    assert SECURITY_TYPES == OLD | {NEW}
    with store.begin() as c:
        historical(c, OLD | {NEW})
        migrate_export_audit(c)
        insert(c, NEW)


@pytest.mark.parametrize('bad', ['extra', 'uppercase'])
def test_migration_does_not_replace_an_incompatible_check(store, bad):
    from app.core.export_audit_migration import migrate_export_audit
    allowed = OLD | {'security.unapproved'} if bad == 'extra' else {name.upper() for name in OLD}
    with store.begin() as c: historical(c, allowed)
    with pytest.raises(RuntimeError, match='Incompatible'):
        with store.begin() as c: migrate_export_audit(c)


def test_migration_rolls_back_table_rebuild_or_alter(store):
    from app.core.export_audit_migration import migrate_export_audit
    with store.begin() as c:
        historical(c)
        insert(c, 'security.authentication')
    with pytest.raises(RuntimeError, match='force rollback'):
        with store.begin() as c:
            migrate_export_audit(c)
            raise RuntimeError('force rollback')
    with store.connect() as c:
        assert c.scalar(text('SELECT count(*) FROM security_audit_events')) == 1
    with pytest.raises(IntegrityError):
        with store.begin() as c: insert(c, NEW)
