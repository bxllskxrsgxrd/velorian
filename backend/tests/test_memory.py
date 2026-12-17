import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from app.core.database import Base
from app.chat.memory import (
	add_memory_decision,
	read_user_memory,
	retrieve_relevant_memory,
	upsert_preference_memory,
	upsert_project_memory,
	should_extract_memory,
)
from app.core.migrations import _create_structured_memory
from app.core.models import StructuredMemoryItem, User


@pytest.fixture
def db():
	engine = create_engine("sqlite:///:memory:")
	Base.metadata.tables["users"].create(bind=engine)
	with engine.begin() as connection:
		_create_structured_memory(connection)
		_create_structured_memory(connection)
	with Session(engine) as session:
		yield session
	engine.dispose()


def test_structured_memory_persists_and_upserts_named_values(db: Session):
	user = User(email="memory@example.com", login="memory", password_hash="hash")
	db.add(user)
	db.commit()

	project = upsert_project_memory(db, user.id, "repository", "velorian")
	project_id = project.id
	upsert_project_memory(db, user.id, "repository", {"name": "velorian", "language": "Python"})
	preference = upsert_preference_memory(db, user.id, "response_style", "detailed")
	preference_id = preference.id
	assert upsert_preference_memory(db, user.id, "response_style", "concise").id == preference_id
	add_memory_decision(db, user.id, "Use branch-scoped summaries")
	add_memory_decision(db, user.id, {"decision": "Keep memory out of chat context"})

	assert db.scalar(select(func.count()).select_from(StructuredMemoryItem).where(
		StructuredMemoryItem.user_id == user.id,
		StructuredMemoryItem.category == "project",
		StructuredMemoryItem.name == "repository",
	)) == 1
	assert db.scalar(select(StructuredMemoryItem.id).where(
		StructuredMemoryItem.user_id == user.id,
		StructuredMemoryItem.category == "project",
		StructuredMemoryItem.name == "repository",
	)) == project_id
	assert read_user_memory(db, user.id) == {
		"project": {"repository": {"name": "velorian", "language": "Python"}},
		"preferences": {"response_style": "concise"},
		"decisions": ["Use branch-scoped summaries", {"decision": "Keep memory out of chat context"}],
	}


def test_structured_memory_is_isolated_by_user(db: Session):
	first = User(email="first-memory@example.com", login="first-memory", password_hash="hash")
	second = User(email="second-memory@example.com", login="second-memory", password_hash="hash")
	db.add_all([first, second])
	db.commit()

	upsert_project_memory(db, first.id, "repository", "first-private-project")
	upsert_project_memory(db, second.id, "repository", "second-private-project")
	add_memory_decision(db, first.id, "first-private-decision")
	add_memory_decision(db, second.id, "second-private-decision")

	assert read_user_memory(db, first.id) == {
		"project": {"repository": "first-private-project"},
		"preferences": {},
		"decisions": ["first-private-decision"],
	}
	assert read_user_memory(db, second.id) == {
		"project": {"repository": "second-private-project"},
		"preferences": {},
		"decisions": ["second-private-decision"],
	}


def test_report_style_alias_is_recalled_across_languages(db: Session):
	user = User(email="report-memory@example.com", login="report-memory", password_hash="hash")
	db.add(user)
	db.commit()

	preference = upsert_preference_memory(db, user.id, "report_style", "brief bullet lists")

	assert preference.name == "response_style"
	assert retrieve_relevant_memory(db, user.id, "Какой формат отчётов я предпочитаю?") == [preference]

	legacy = StructuredMemoryItem(
		user_id=user.id,
		category="preferences",
		name="report_style",
		value="brief bullet lists",
	)
	db.add(legacy)
	db.commit()

	assert legacy in retrieve_relevant_memory(db, user.id, "Какой формат отчётов я предпочитаю?")


def test_legacy_uppercase_preference_keeps_global_search_priority(db: Session):
	user = User(email="case-memory@example.com", login="case-memory", password_hash="hash")
	db.add(user)
	db.commit()
	preference = StructuredMemoryItem(user_id=user.id, category="preferences", name="LANGUAGE", value="ru")
	db.add(preference)
	db.commit()
	upsert_project_memory(db, user.id, "language", "Python")
	assert retrieve_relevant_memory(db, user.id, "language", limit=1) == [preference]


@pytest.mark.parametrize("message", [
	"Не запоминай это.",
	" НЕ   СОХРАНЯЙ это в память!",
	"Не нужно запоминать, что я предпочитаю Python.",
	"Не добавляй это в долгосрочную память.",
	"Не учитывай это в будущих разговорах. Я предпочитаю Python.",
	"Запомни мой проект. Не запоминай, что я предпочитаю Python.",
	"Don't remember this.",
	"Do not save this to memory.",
	"DON'T STORE this information. I prefer Python.",
	"Забудь, что я предпочитаю Python.",
	"Удали из памяти, что я предпочитаю Python.",
	"Forget that I prefer Python.",
	"Remove from memory that I prefer Python.",
])
def test_memory_opt_out_and_forget_commands_are_not_extracted(message):
	assert not should_extract_memory(message)


@pytest.mark.parametrize("message", [
	"Только сегодня отвечай на английском.",
	"Для этой задачи используй Vue.",
	"В этом диалоге отвечай кратко.",
	"В этом диалоге я предпочитаю краткие ответы.",
	"Только сегодня всегда отвечай на английском.",
	"Сейчас представь себя преподавателем.",
	"For this conversation only, use English.",
	"For this conversation only, I prefer English.",
	"Just for this task, use Python.",
	"Например, я предпочитаю Python.",
	"Представь, что я предпочитаю Python.",
	"Переведи фразу «Я предпочитаю Python».",
	"Мой коллега предпочитает React.",
	"Imagine that I prefer Java.",
	"If I prefer Java, would you remember it?",
	"Допустим, я предпочитаю Python.",
	'Translate "I prefer Python".',
	"«Я предпочитаю Python»",
])
def test_temporary_or_nonfactual_messages_are_not_extracted(message):
	assert not should_extract_memory(message)


@pytest.mark.parametrize("message", [
	"Запомни, что я использую React.",
	"Я предпочитаю краткие ответы.",
	"Всегда отвечай мне на русском.",
	"Я не люблю длинные ответы.",
	"Я больше не использую Vue, теперь использую React.",
	"Не забывай, что мой основной язык TypeScript.",
	"Не забудь запомнить, что мой основной язык TypeScript.",
	"I prefer concise answers.",
	"Don't forget that I prefer concise answers.",
	"Remember that I use PostgreSQL.",
	"Я сегодня решил использовать PostgreSQL как основную БД проекта.",
])
def test_durable_memory_intents_still_reach_extractor(message):
	assert should_extract_memory(message)
