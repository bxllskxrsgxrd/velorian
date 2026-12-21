from collections.abc import Generator

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.core.config import settings


class Base(DeclarativeBase):
	pass


is_sqlite = settings.database_url.startswith("sqlite")
connect_args = {"check_same_thread": False} if is_sqlite else {"connect_timeout": settings.database_connect_timeout_seconds}
engine_options = {"connect_args": connect_args, "pool_pre_ping": True}
if not is_sqlite:
	engine_options.update(pool_size=settings.database_pool_size, max_overflow=settings.database_max_overflow, pool_recycle=1800, pool_timeout=settings.database_pool_timeout_seconds)
engine = create_engine(settings.database_url, **engine_options)

if is_sqlite:
	@event.listens_for(engine, "connect")
	def _enable_sqlite_foreign_keys(dbapi_connection, _connection_record):
		cursor = dbapi_connection.cursor()
		cursor.execute("PRAGMA foreign_keys=ON")
		cursor.close()
		dbapi_connection.create_function(
			"casefold",
			1,
			lambda value: str(value).casefold().replace("ё", "е") if value is not None else "",
			deterministic=True,
		)

SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def init_database() -> None:
	from app.core import models  # noqa: F401
	from app.core.migrations import run_migrations

	existing_tables = [table for name, table in Base.metadata.tables.items() if name not in {"message_ratings", "knowledge_items"}]
	Base.metadata.create_all(bind=engine, tables=existing_tables)
	if engine.dialect.name == "sqlite":
		# SQLite cannot replace legacy UNIQUE/FK constraints while child tables are
		# protected. Disable FK enforcement only around the transactional rebuild.
		with engine.connect() as connection:
			connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
			connection.commit()
			try:
				with connection.begin():
					run_migrations(connection)
					if connection.execute(text("PRAGMA foreign_key_check")).first():
						raise RuntimeError("Database foreign key violation after migration")
			finally:
				connection.exec_driver_sql("PRAGMA foreign_keys=ON")
				connection.commit()
	else:
		with engine.begin() as connection:
			run_migrations(connection)
	columns = {column["name"] for column in inspect(engine).get_columns("messages")}
	boolean_default = "1" if engine.dialect.name == "sqlite" else "TRUE"
	statements = {
		"branch_group_id": "ALTER TABLE messages ADD COLUMN branch_group_id VARCHAR(36)",
		"reply_to_id": "ALTER TABLE messages ADD COLUMN reply_to_id VARCHAR(36)",
		"is_active": f"ALTER TABLE messages ADD COLUMN is_active BOOLEAN NOT NULL DEFAULT {boolean_default}",
	}
	with engine.begin() as connection:
		for column, statement in statements.items():
			if column not in columns:
				connection.execute(text(statement))


def get_db() -> Generator[Session, None, None]:
	db = SessionLocal()
	try:
		yield db
	finally:
		db.close()


def file_transaction_limits(db: Session) -> None:
	"""Only file upload/update transactions; never change migration/budget defaults."""
	if db.get_bind().dialect.name == "postgresql":
		db.execute(text("SELECT set_config('statement_timeout', :value, true)"),
			{"value": str(settings.file_database_statement_timeout_ms)})
		db.execute(text("SELECT set_config('lock_timeout', :value, true)"),
			{"value": str(settings.file_database_lock_timeout_ms)})
