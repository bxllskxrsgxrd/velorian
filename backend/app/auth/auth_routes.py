from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.auth import (
	COOKIE_NAME,
	create_session_token,
	get_current_user,
	hash_password,
	normalize_email,
	normalize_login,
	verify_password,
)
from app.core.config import settings
from app.auth.csrf import CSRF_COOKIE_NAME, issue_csrf_token
from app.core.database import get_db
from app.core.errors import AppError
from app.knowledge.knowledge import ensure_default_approaches
from app.core.models import User
from app.core.observability import record_activity_event
from app.core.rate_limit import rate_limiter
from app.auth.roles import UserRole, parse_user_role
from app.core import security_audit as security


router = APIRouter(prefix=f"{settings.api_prefix}/auth", tags=["auth"])


class RegisterPayload(BaseModel):
	login: str = Field(min_length=3, max_length=80, pattern=r"^[^\s@]+$")
	email: str = Field(min_length=3, max_length=320)
	password: str = Field(min_length=8, max_length=128)


class LoginPayload(BaseModel):
	identifier: str = Field(min_length=3, max_length=320)
	password: str = Field(min_length=8, max_length=128)


def _set_session_cookie(response: Response, user_id: str) -> None:
	response.set_cookie(
		COOKIE_NAME,
		create_session_token(user_id),
		httponly=True,
		secure=settings.cookie_secure,
		samesite="lax",
		max_age=14 * 24 * 60 * 60,
		path="/",
	)


def _auth_user_payload(user: User) -> dict[str, str]:
	return {
		"id": user.id,
		"email": user.email,
		"login": user.login,
		"role": parse_user_role(user.role).value,
	}


@router.get("/csrf")
def csrf_token(request: Request, response: Response):
	return {"csrfToken": issue_csrf_token(request, response)}


@router.post("/register")
def register(payload: RegisterPayload, request: Request, response: Response, db: Session = Depends(get_db)):
	rate_limiter.check(f"auth:{request.client.host if request.client else 'unknown'}")
	if not settings.allow_registration:
		raise AppError(403, "REGISTRATION_DISABLED", "Регистрация отключена")
	email = normalize_email(payload.email)
	login = normalize_login(payload.login)
	if "@" not in email:
		raise AppError(422, "INVALID_EMAIL", "Введите корректный email", {"field": "email"})
	if db.scalar(select(User.id).where(User.login == login)):
		raise AppError(409, "LOGIN_EXISTS", "Пользователь с таким логином уже существует", {"field": "login"})
	if db.scalar(select(User.id).where(User.email == email)):
		raise AppError(409, "EMAIL_EXISTS", "Пользователь с таким email уже существует", {"field": "email"})
	user = User(
		login=login,
		email=email,
		password_hash=hash_password(payload.password),
		role=UserRole.USER,
	)
	db.add(user)
	try:
		db.flush()
		ensure_default_approaches(db, user.id)
		security.require_event(db, security.make_event("security.account_created", status="success", subject_user_id=user.id))
		db.commit()
	except security.SecurityAuditError:
		db.rollback()
		raise
	except IntegrityError as error:
		db.rollback()
		if db.scalar(select(User.id).where(User.login == login)):
			raise AppError(409, "LOGIN_EXISTS", "Пользователь с таким логином уже существует", {"field": "login"}) from error
		raise AppError(409, "EMAIL_EXISTS", "Пользователь с таким email уже существует", {"field": "email"}) from error
	_set_session_cookie(response, user.id)
	csrf = issue_csrf_token(request, response, rotate=True)
	record_activity_event(
		user_id=user.id,
		event_type="auth.registered",
		resource_type="user",
		resource_id=user.id,
		correlation_id=request.state.request_id,
	)
	return {"user": _auth_user_payload(user), "csrfToken": csrf}


@router.post("/login")
def login(payload: LoginPayload, request: Request, response: Response, db: Session = Depends(get_db)):
	rate_limiter.check(f"auth:{request.client.host if request.client else 'unknown'}")
	identifier = payload.identifier.strip()
	user = db.scalar(select(User).where(or_(
		User.email == normalize_email(identifier),
		User.login == normalize_login(identifier),
	)))
	if user is None or not verify_password(payload.password, user.password_hash):
		raise AppError(401, "INVALID_CREDENTIALS", "Неверный email, логин или пароль")
	user_id = user.id
	user_payload = _auth_user_payload(user)
	db.rollback()
	try:
		security.require_event(db, security.make_event("security.authentication", status="success", actor_type="user", actor_user_id=user_id, subject_user_id=user_id))
		db.commit()
	except Exception:
		db.rollback()
		raise security.SecurityAuditError() from None
	_set_session_cookie(response, user_id)
	csrf = issue_csrf_token(request, response, rotate=True)
	record_activity_event(
		user_id=user_id,
		event_type="auth.login",
		resource_type="user",
		resource_id=user_id,
		correlation_id=request.state.request_id,
	)
	return {"user": user_payload, "csrfToken": csrf}


@router.post("/logout")
def logout(request: Request, response: Response, db: Session = Depends(get_db)):
	user_id: str | None = None
	session_token = request.cookies.get(COOKIE_NAME)
	if session_token:
		try:
			user_id = get_current_user(session_token=session_token, db=db).id
		except AppError:
			pass
		except Exception:
			security.failed("storage")
		try:
			db.rollback()
		except Exception:
			security.failed("storage")
	response.delete_cookie(COOKIE_NAME, path="/")
	response.delete_cookie(CSRF_COOKIE_NAME, path="/")
	try:
		security.best_effort_outcome(security.make_event("security.session_ended", status="success", actor_type="user" if user_id else "anonymous", actor_user_id=user_id))
	except Exception:
		security.failed("invalid")
	if user_id is not None:
		record_activity_event(
			user_id=user_id,
			event_type="auth.logout",
			resource_type="user",
			resource_id=user_id,
			correlation_id=request.state.request_id,
		)
	return {"ok": True}


@router.get("/me")
def me(user: User = Depends(get_current_user)):
	return {"user": _auth_user_payload(user)}
