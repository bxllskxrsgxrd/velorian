from collections.abc import Callable

from sqlalchemy import Column, DateTime, MetaData, String, Table, inspect, insert, select, text
from sqlalchemy.engine import Connection

from app.core.models import new_id, utc_now


MIGRATION_METADATA = MetaData()
SCHEMA_MIGRATIONS = Table(
	"schema_migrations",
	MIGRATION_METADATA,
	Column("version", String(64), primary_key=True),
	Column("applied_at", DateTime(timezone=True), nullable=False),
)


def _create_ratings_and_knowledge(connection: Connection) -> None:
	from app.core.database import Base

	for table_name in ("message_ratings", "knowledge_items"):
		Base.metadata.tables[table_name].create(bind=connection, checkfirst=True)


def _add_storage_keys(connection: Connection) -> None:
	inspector = inspect(connection)
	for table_name in ("attachments", "knowledge_items"):
		columns = {column["name"] for column in inspector.get_columns(table_name)}
		if "storage_key" not in columns:
			connection.execute(text(f"ALTER TABLE {table_name} ADD COLUMN storage_key VARCHAR(1024)"))
	index_statements = (
		"CREATE INDEX IF NOT EXISTS ix_attachments_storage_key ON attachments (storage_key)",
		"CREATE INDEX IF NOT EXISTS ix_knowledge_items_storage_key ON knowledge_items (storage_key)",
	)
	for statement in index_statements:
		connection.execute(text(statement))


def _add_message_error_fields(connection: Connection) -> None:
	columns = {column["name"] for column in inspect(connection).get_columns("messages")}
	statements = {
		"error_code": "ALTER TABLE messages ADD COLUMN error_code VARCHAR(64)",
		"request_id": "ALTER TABLE messages ADD COLUMN request_id VARCHAR(128)",
	}
	for column, statement in statements.items():
		if column not in columns:
			connection.execute(text(statement))


def _add_message_search_mode(connection: Connection) -> None:
	columns = {column["name"] for column in inspect(connection).get_columns("messages")}
	if "search_mode" not in columns:
		connection.execute(text("ALTER TABLE messages ADD COLUMN search_mode VARCHAR(16) NOT NULL DEFAULT 'none'"))


def _add_message_model_id(connection: Connection) -> None:
	columns = {column["name"] for column in inspect(connection).get_columns("messages")}
	if "model_id" not in columns:
		connection.execute(text("ALTER TABLE messages ADD COLUMN model_id VARCHAR(64)"))


def _add_knowledge_sources_and_indexes(connection: Connection) -> None:
	message_columns = {column["name"] for column in inspect(connection).get_columns("messages")}
	if "knowledge_sources" not in message_columns:
		connection.execute(text("ALTER TABLE messages ADD COLUMN knowledge_sources JSON"))
	for statement in (
		"CREATE INDEX IF NOT EXISTS ix_knowledge_user_rating ON knowledge_items (user_id, rating)",
		"CREATE INDEX IF NOT EXISTS ix_knowledge_user_updated ON knowledge_items (user_id, updated_at, id)",
	):
		connection.execute(text(statement))


def _add_knowledge_created_index(connection: Connection) -> None:
	connection.execute(text(
		"CREATE INDEX IF NOT EXISTS ix_knowledge_user_created ON knowledge_items (user_id, created_at, id)"
	))


def _add_knowledge_approaches(connection: Connection) -> None:
	from app.core.database import Base

	approach_table = Base.metadata.tables["knowledge_approaches"]
	approach_table.create(bind=connection, checkfirst=True)
	columns = {column["name"] for column in inspect(connection).get_columns("knowledge_items")}
	if "approach_id" not in columns:
		connection.execute(text(
			"ALTER TABLE knowledge_items ADD COLUMN approach_id VARCHAR(36) "
			"REFERENCES knowledge_approaches(id) ON DELETE SET NULL"
		))
	for statement in (
		"CREATE INDEX IF NOT EXISTS ix_knowledge_items_approach_id ON knowledge_items (approach_id)",
		"CREATE INDEX IF NOT EXISTS ix_knowledge_user_active_approach ON knowledge_items (user_id, is_active, approach_id)",
	):
		connection.execute(text(statement))

	existing = set(connection.execute(select(approach_table.c.user_id, approach_table.c.slug)).all())
	user_ids = list(connection.scalars(text("SELECT id FROM users")))
	for user_id in user_ids:
		for name, slug in (("Интервью", "интервью"), ("Шоу", "шоу")):
			if (user_id, slug) not in existing:
				connection.execute(insert(approach_table).values(
					id=new_id(), user_id=user_id, name=name, slug=slug, created_at=utc_now(), updated_at=utc_now(),
				))


def _add_trash_timestamps(connection: Connection) -> None:
	column_type = "DATETIME" if connection.dialect.name == "sqlite" else "TIMESTAMP WITH TIME ZONE"
	for table_name in ("conversations", "knowledge_items"):
		columns = {column["name"] for column in inspect(connection).get_columns(table_name)}
		if "deleted_at" not in columns:
			connection.execute(text(f"ALTER TABLE {table_name} ADD COLUMN deleted_at {column_type}"))
		connection.execute(text(
			f"CREATE INDEX IF NOT EXISTS ix_{table_name}_deleted_at ON {table_name} (deleted_at)"
		))


def _add_knowledge_current_files(connection: Connection) -> None:
	columns = {column["name"] for column in inspect(connection).get_columns("knowledge_items")}
	statements = {
		"current_filename": "ALTER TABLE knowledge_items ADD COLUMN current_filename VARCHAR(255)",
		"current_mime_type": "ALTER TABLE knowledge_items ADD COLUMN current_mime_type VARCHAR(160)",
		"current_storage_key": "ALTER TABLE knowledge_items ADD COLUMN current_storage_key VARCHAR(1024)",
	}
	for column, statement in statements.items():
		if column not in columns:
			connection.execute(text(statement))


def _expand_knowledge_approaches(connection: Connection) -> None:
	columns = {column["name"] for column in inspect(connection).get_columns("knowledge_approaches")}
	statements = {
		"description": "ALTER TABLE knowledge_approaches ADD COLUMN description TEXT NOT NULL DEFAULT ''",
		"purpose": "ALTER TABLE knowledge_approaches ADD COLUMN purpose TEXT NOT NULL DEFAULT ''",
		"characteristics": "ALTER TABLE knowledge_approaches ADD COLUMN characteristics JSON NOT NULL DEFAULT '[]'",
		"structure": "ALTER TABLE knowledge_approaches ADD COLUMN structure JSON NOT NULL DEFAULT '[]'",
		"writing_guidelines": "ALTER TABLE knowledge_approaches ADD COLUMN writing_guidelines JSON NOT NULL DEFAULT '[]'",
		"avoid": "ALTER TABLE knowledge_approaches ADD COLUMN avoid JSON NOT NULL DEFAULT '[]'",
		"example_knowledge_item_ids": "ALTER TABLE knowledge_approaches ADD COLUMN example_knowledge_item_ids JSON NOT NULL DEFAULT '[]'",
		"is_active": "ALTER TABLE knowledge_approaches ADD COLUMN is_active BOOLEAN NOT NULL DEFAULT TRUE",
	}
	for column, statement in statements.items():
		if column not in columns:
			connection.execute(text(statement))
	connection.execute(text(
		"CREATE INDEX IF NOT EXISTS ix_knowledge_approaches_is_active ON knowledge_approaches (is_active)"
	))


def _add_knowledge_approach_ratings(connection: Connection) -> None:
	columns = {column["name"] for column in inspect(connection).get_columns("knowledge_approaches")}
	if "rating" not in columns:
		connection.execute(text("ALTER TABLE knowledge_approaches ADD COLUMN rating INTEGER"))
	connection.execute(text(
		"CREATE INDEX IF NOT EXISTS ix_knowledge_approach_user_rating ON knowledge_approaches (user_id, rating)"
	))


def _add_user_logins(connection: Connection) -> None:
	columns = {column["name"] for column in inspect(connection).get_columns("users")}
	if "login" not in columns:
		connection.execute(text("ALTER TABLE users ADD COLUMN login VARCHAR(80)"))
	rows = connection.execute(text("SELECT id, email, login FROM users ORDER BY created_at, id")).mappings()
	used = {row["login"] for row in rows if row["login"]}
	rows = connection.execute(text("SELECT id, email, login FROM users ORDER BY created_at, id")).mappings()
	for row in rows:
		if row["login"]:
			continue
		base = (row["email"].partition("@")[0].strip().lower() or f"user-{row['id'][:8]}")[:80]
		candidate = base
		index = 2
		while candidate in used:
			suffix = f"-{index}"
			candidate = f"{base[:80 - len(suffix)]}{suffix}"
			index += 1
		connection.execute(text("UPDATE users SET login = :login WHERE id = :user_id"), {
			"login": candidate, "user_id": row["id"],
		})
		used.add(candidate)
	connection.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_login ON users (login)"))
	if connection.dialect.name == "postgresql":
		connection.execute(text("ALTER TABLE users ALTER COLUMN login SET NOT NULL"))


def _add_user_roles(connection: Connection) -> None:
	columns = {column["name"] for column in inspect(connection).get_columns("users")}
	if "role" not in columns:
		connection.execute(text(
			"ALTER TABLE users ADD COLUMN role VARCHAR(16) NOT NULL DEFAULT 'user'"
		))
	connection.execute(text("UPDATE users SET role = 'user' WHERE role IS NULL"))
	if connection.dialect.name == "postgresql":
		constraints = {
			constraint["name"]
			for constraint in inspect(connection).get_check_constraints("users")
		}
		if "ck_users_role" not in constraints:
			connection.execute(text(
				"ALTER TABLE users ADD CONSTRAINT ck_users_role "
				"CHECK (role IN ('user', 'admin', 'owner'))"
			))
	connection.execute(text(
		"CREATE UNIQUE INDEX IF NOT EXISTS uq_users_single_owner "
		"ON users (role) WHERE role = 'owner'"
	))


def _create_branch_summaries(connection: Connection) -> None:
	from app.core.database import Base

	Base.metadata.tables["branch_summaries"].create(bind=connection, checkfirst=True)


def _create_structured_memory(connection: Connection) -> None:
	from app.core.database import Base

	Base.metadata.tables["structured_memory_items"].create(bind=connection, checkfirst=True)


def _create_role_change_audits(connection: Connection) -> None:
	from app.core.database import Base

	Base.metadata.tables["role_change_audits"].create(bind=connection, checkfirst=True)


def _create_observability_events(connection: Connection) -> None:
	from app.core.database import Base

	for table_name in ("ai_usage_events", "activity_events"):
		Base.metadata.tables[table_name].create(bind=connection, checkfirst=True)


def _create_generation_runs(connection: Connection) -> None:
	from app.core.database import Base

	Base.metadata.tables["generation_runs"].create(bind=connection, checkfirst=True)


def _create_memory_extraction_runs(connection: Connection) -> None:
	from app.core.database import Base
	Base.metadata.tables["memory_extraction_runs"].create(bind=connection, checkfirst=True)


def _add_memory_provenance(connection: Connection) -> None:
	columns = {column["name"] for column in inspect(connection).get_columns("structured_memory_items")}
	timestamp = "TIMESTAMP WITH TIME ZONE" if connection.dialect.name == "postgresql" else "DATETIME"
	for name, kind in (("source_message_id", "VARCHAR(36)"),
		("source_generation_run_id", "VARCHAR(36)"), ("source_created_at", timestamp)):
		if name not in columns:
			connection.execute(text(f"ALTER TABLE structured_memory_items ADD COLUMN {name} {kind}"))


def _add_projects_and_memory_scopes(connection: Connection) -> None:
	"""Add owner-checked project references and preserve legacy Memory as unassigned."""
	from app.core.database import Base

	conversation_columns = {column["name"] for column in inspect(connection).get_columns("conversations")}
	memory_columns = {column["name"] for column in inspect(connection).get_columns("structured_memory_items")}
	if connection.dialect.name == "sqlite":
		if ("project_id" not in conversation_columns or "scope" not in memory_columns) and connection.scalar(text("PRAGMA foreign_keys")):
			raise RuntimeError("SQLite project migration requires foreign_keys=OFF before the transaction")
	Base.metadata.tables["projects"].create(connection, checkfirst=True)
	if connection.dialect.name == "sqlite":
		if "project_id" not in conversation_columns:
			connection.execute(text("""CREATE TABLE conversations_p1 (
				id VARCHAR(36) PRIMARY KEY, user_id VARCHAR(36) NOT NULL REFERENCES users(id) ON DELETE CASCADE,
				project_id VARCHAR(36), title VARCHAR(160) NOT NULL, created_at DATETIME NOT NULL,
				updated_at DATETIME NOT NULL, deleted_at DATETIME,
				CONSTRAINT fk_conversations_owner_project FOREIGN KEY (user_id, project_id)
				REFERENCES projects(user_id, id))"""))
			connection.execute(text("""INSERT INTO conversations_p1
				(id, user_id, project_id, title, created_at, updated_at, deleted_at)
				SELECT id, user_id, NULL, title, created_at, updated_at, deleted_at FROM conversations"""))
			connection.execute(text("DROP TABLE conversations"))
			connection.execute(text("ALTER TABLE conversations_p1 RENAME TO conversations"))
			for index in Base.metadata.tables["conversations"].indexes:
				index.create(connection, checkfirst=True)
		if "scope" not in memory_columns:
			connection.execute(text("""CREATE TABLE structured_memory_items_p1 (
				id VARCHAR(36) PRIMARY KEY, user_id VARCHAR(36) NOT NULL REFERENCES users(id) ON DELETE CASCADE,
				scope VARCHAR(16) NOT NULL DEFAULT 'unassigned', project_id VARCHAR(36),
				category VARCHAR(16) NOT NULL, name VARCHAR(160), value JSON NOT NULL,
				source_message_id VARCHAR(36), source_generation_run_id VARCHAR(36), source_created_at DATETIME,
				created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL,
				CONSTRAINT ck_structured_memory_scope CHECK (scope IN ('global', 'project', 'unassigned')),
				CONSTRAINT ck_structured_memory_scope_project CHECK ((scope = 'project' AND project_id IS NOT NULL)
					OR (scope IN ('global', 'unassigned') AND project_id IS NULL)),
				CONSTRAINT ck_structured_memory_category CHECK (category IN ('project', 'preferences', 'decisions')),
				CONSTRAINT ck_structured_memory_name CHECK ((category = 'decisions' AND name IS NULL)
					OR (category IN ('project', 'preferences') AND name IS NOT NULL)),
				CONSTRAINT fk_structured_memory_owner_project FOREIGN KEY (user_id, project_id)
				REFERENCES projects(user_id, id))"""))
			connection.execute(text("""INSERT INTO structured_memory_items_p1
				(id, user_id, scope, project_id, category, name, value, source_message_id,
				source_generation_run_id, source_created_at, created_at, updated_at)
				SELECT id, user_id, 'unassigned', NULL, category, name, value, source_message_id,
				source_generation_run_id, source_created_at, created_at, updated_at FROM structured_memory_items"""))
			connection.execute(text("DROP TABLE structured_memory_items"))
			connection.execute(text("ALTER TABLE structured_memory_items_p1 RENAME TO structured_memory_items"))
			for index in Base.metadata.tables["structured_memory_items"].indexes:
				index.create(connection, checkfirst=True)
		if connection.execute(text("PRAGMA foreign_key_check")).first():
			raise RuntimeError("SQLite foreign key violation after project migration")
		return

	if "project_id" not in conversation_columns:
		connection.execute(text("ALTER TABLE conversations ADD COLUMN project_id VARCHAR(36)"))
		connection.execute(text("ALTER TABLE conversations ADD CONSTRAINT fk_conversations_owner_project FOREIGN KEY (user_id, project_id) REFERENCES projects(user_id, id)"))
		for index in Base.metadata.tables["conversations"].indexes:
			index.create(connection, checkfirst=True)
	if "scope" not in memory_columns:
		connection.execute(text("ALTER TABLE structured_memory_items ADD COLUMN scope VARCHAR(16) NOT NULL DEFAULT 'unassigned'"))
		connection.execute(text("ALTER TABLE structured_memory_items ADD COLUMN project_id VARCHAR(36)"))
		connection.execute(text("ALTER TABLE structured_memory_items DROP CONSTRAINT uq_structured_memory_user_category_name"))
		connection.execute(text("ALTER TABLE structured_memory_items ADD CONSTRAINT ck_structured_memory_scope CHECK (scope IN ('global', 'project', 'unassigned'))"))
		connection.execute(text("ALTER TABLE structured_memory_items ADD CONSTRAINT ck_structured_memory_scope_project CHECK ((scope = 'project' AND project_id IS NOT NULL) OR (scope IN ('global', 'unassigned') AND project_id IS NULL))"))
		connection.execute(text("ALTER TABLE structured_memory_items ADD CONSTRAINT fk_structured_memory_owner_project FOREIGN KEY (user_id, project_id) REFERENCES projects(user_id, id)"))
		for index in Base.metadata.tables["structured_memory_items"].indexes:
			index.create(connection, checkfirst=True)


from app.core.budget_migration import create_ai_budgets


from app.core.diagnostic_migration import migrate_diagnostics
from app.core.security_migration import migrate_security
from app.core.export_audit_migration import migrate_export_audit


MIGRATIONS: tuple[tuple[str, Callable[[Connection], None]], ...] = (
	("20260825_01_ratings_and_knowledge", _create_ratings_and_knowledge),
	("20260825_02_storage_keys", _add_storage_keys),
	("20260826_01_message_error_fields", _add_message_error_fields),
	("20260826_02_message_search_mode", _add_message_search_mode),
	("20260826_03_knowledge_sources_and_indexes", _add_knowledge_sources_and_indexes),
	("20260826_04_knowledge_created_index", _add_knowledge_created_index),
	("20260827_01_knowledge_approaches", _add_knowledge_approaches),
	("20260904_01_unified_trash", _add_trash_timestamps),
	("20260911_01_knowledge_current_files", _add_knowledge_current_files),
	("20260916_01_expand_knowledge_approaches", _expand_knowledge_approaches),
	("20260928_01_knowledge_approach_ratings", _add_knowledge_approach_ratings),
	("20260928_02_user_logins", _add_user_logins),
	("20261002_01_branch_summaries", _create_branch_summaries),
	("20261007_01_structured_memory", _create_structured_memory),
	("20261113_01_message_model_id", _add_message_model_id),
	("20261117_01_user_roles", _add_user_roles),
	("20261117_02_role_change_audits", _create_role_change_audits),
	("20261118_01_observability_events", _create_observability_events),
	("20261118_02_generation_runs", _create_generation_runs),
	("20261217_01_memory_provenance", _add_memory_provenance),
	("20261217_02_memory_extraction_runs", _create_memory_extraction_runs),
	("20261217_03_projects_memory_scopes", _add_projects_and_memory_scopes),
	("20261221_01_ai_budgets", create_ai_budgets),
	("20261224_01_diagnostic_links", migrate_diagnostics),
	("20261224_02_security_audit", migrate_security),
	("20261228_01_diagnostics_export_audit", migrate_export_audit),
)


def run_migrations(connection: Connection) -> None:
	SCHEMA_MIGRATIONS.create(bind=connection, checkfirst=True)
	applied = set(connection.scalars(select(SCHEMA_MIGRATIONS.c.version)))
	for version, migration in MIGRATIONS:
		if version in applied:
			continue
		migration(connection)
		connection.execute(insert(SCHEMA_MIGRATIONS).values(version=version, applied_at=utc_now()))
