import argparse
import getpass
import sys
import warnings

from sqlalchemy import Engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from pydantic import ValidationError

from app.auth.auth import hash_password, normalize_email, normalize_login
from app.auth.auth_routes import RegisterPayload
from app.core.config import settings
from app.core.models import User
from app.knowledge.knowledge import ensure_default_approaches

from app.core.database import engine, init_database
from app.auth.roles import UserRole
from app.core import security_audit as security
from app.core import diagnostic_context as diagnostics


class BootstrapOwnerError(RuntimeError):
	pass


def bootstrap_owner(user_id: str, database_engine: Engine | None = None) -> None:
	user_id = user_id.strip()
	if not user_id:
		raise BootstrapOwnerError("Укажите непустой ID пользователя")
	database_engine = database_engine or engine
	try:
		with diagnostics.diagnostic_scope(diagnostics.DiagnosticContext.for_request()), database_engine.begin() as connection:
			user_exists = connection.scalar(
				text("SELECT 1 FROM users WHERE id = :user_id"),
				{"user_id": user_id},
			)
			if user_exists is None:
				raise BootstrapOwnerError(f"Пользователь с ID {user_id} не найден")
			result = connection.execute(text(
				"UPDATE users SET role = :owner_role "
				"WHERE id = :user_id "
				"AND NOT EXISTS (SELECT 1 FROM users WHERE role = :owner_role)"
			), {
				"owner_role": UserRole.OWNER.value,
				"user_id": user_id,
			})
			if result.rowcount != 1:
				raise BootstrapOwnerError(
					"Владелец уже назначен; повторная инициализация запрещена"
				)
			with Session(bind=connection, join_transaction_mode="rollback_only") as db:
				security.require_event(db, security.make_event("security.owner_assigned", status="success", actor_type="operator", subject_user_id=user_id, source="cli"))
				db.commit()
	except IntegrityError as error:
		raise BootstrapOwnerError(
			"Владелец уже назначен или был назначен конкурентной командой"
		) from error


def _parser() -> argparse.ArgumentParser:
	parser = argparse.ArgumentParser(prog="python -m app.admin_cli")
	subcommands = parser.add_subparsers(dest="command", required=True)
	bootstrap = subcommands.add_parser(
		"bootstrap-owner",
		help="Одноразово назначить первого владельца существующему пользователю",
	)
	bootstrap.add_argument("--user-id", required=True, help="ID существующего пользователя")
	create = subcommands.add_parser("create-user", help="Создать приглашённого пользователя без публичной регистрации")
	create.add_argument("--login", required=True)
	create.add_argument("--email", required=True)
	return parser


def main(argv: list[str] | None = None) -> int:
	arguments = _parser().parse_args(argv)
	if arguments.command == "create-user":
		try:
			with warnings.catch_warnings():
				warnings.simplefilter("error", getpass.GetPassWarning)
				password = getpass.getpass("Пароль: ")
				confirmation = getpass.getpass("Повторите пароль: ")
			if password != confirmation:
				raise ValueError("Пароли не совпадают")
			payload = RegisterPayload(login=arguments.login, email=arguments.email, password=password)
			email = normalize_email(payload.email)
			if "@" not in email:
				raise ValueError("Введите корректный email")
			settings.validate_production()
			init_database()
			with diagnostics.diagnostic_scope(diagnostics.DiagnosticContext.for_request()), Session(engine) as db:
				user = User(login=normalize_login(payload.login), email=email,
					password_hash=hash_password(payload.password), role=UserRole.USER)
				db.add(user)
				db.flush()
				ensure_default_approaches(db, user.id)
				user_id = user.id
				security.require_event(db, security.make_event("security.account_created", status="success", actor_type="operator", subject_user_id=user_id, source="cli"))
				db.commit()
		except getpass.GetPassWarning:
			print("Ошибка: требуется терминал со скрытым вводом пароля", file=sys.stderr)
			return 1
		except ValidationError:
			print("Ошибка: некорректный логин, email или пароль (8–128 символов)", file=sys.stderr)
			return 1
		except IntegrityError:
			print("Ошибка: логин или email уже существует", file=sys.stderr)
			return 1
		except (ValueError, RuntimeError, EOFError, security.SecurityAuditError) as error:
			print(f"Ошибка: {error}", file=sys.stderr)
			return 1
		print(f"Создан пользователь {user_id}, роль user")
		return 0
	if arguments.command == "bootstrap-owner":
		try:
			init_database()
			bootstrap_owner(arguments.user_id)
		except (BootstrapOwnerError, security.SecurityAuditError) as error:
			print(f"Ошибка: {error}", file=sys.stderr)
			return 1
		print(f"Пользователь {arguments.user_id} назначен владельцем")
		return 0
	return 2


if __name__ == "__main__":
	raise SystemExit(main())
