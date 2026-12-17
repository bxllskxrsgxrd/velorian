import pytest
from datetime import datetime, timedelta, timezone
from uuid import uuid4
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


def _seed_ranked_memory(db: Session, values: list[tuple[str, str | None, object]]) -> tuple[User, list[StructuredMemoryItem]]:
	identity = uuid4().hex
	user = User(email=f"ranked-{identity}@example.test", login=f"ranked-{identity}", password_hash="test")
	db.add(user)
	db.flush()
	base = datetime(2026, 1, 1, tzinfo=timezone.utc)
	items = []
	for offset, (category, name, value) in enumerate(values):
		stamp = base + timedelta(seconds=offset)
		item = StructuredMemoryItem(user_id=user.id, category=category, name=name, value=value,
			created_at=stamp, updated_at=stamp)
		db.add(item)
		items.append(item)
	db.commit()
	return user, items


def test_ranked_memory_skips_exact_and_whitespace_duplicates_then_fills_top_five(db: Session):
	user, items = _seed_ranked_memory(db, [
		("decisions", None, "Use React for frontend"),
		("decisions", None, "Use React for frontend"),
		("decisions", None, "Use   React for frontend"),
		("project", "language", "JavaScript"),
		("project", "database", "PostgreSQL"),
		("project", "backend", "FastAPI"),
		("project", "deployment", "Docker"),
	])
	selected = retrieve_relevant_memory(db, user.id, "React frontend JavaScript PostgreSQL FastAPI Docker")
	assert [item.id for item in selected] == [items[index].id for index in (2, 6, 5, 4, 3)]
	assert [item.value for item in selected] == [
		"Use   React for frontend", "Docker", "FastAPI", "PostgreSQL", "JavaScript"]
	assert db.scalar(select(func.count()).select_from(StructuredMemoryItem).where(
		StructuredMemoryItem.user_id == user.id)) == 7
	with Session(db.get_bind()) as fresh:
		assert [(item.id, item.value, item.updated_at) for item in fresh.scalars(select(StructuredMemoryItem).where(
			StructuredMemoryItem.user_id == user.id).order_by(StructuredMemoryItem.created_at))] == [
			(item.id, item.value, item.updated_at) for item in items]


def test_alias_duplicate_keeps_more_relevant_candidate_before_newer_one(db: Session):
	user, items = _seed_ranked_memory(db, [
		("preferences", "answer_format", "brief"),
		("preferences", "format", "brief"),
	])
	assert retrieve_relevant_memory(db, user.id, "answer format", limit=2) == [items[0]]


def test_equal_rank_and_timestamp_keep_existing_id_order(db: Session):
	user, items = _seed_ranked_memory(db, [
		("decisions", None, "Use React for frontend"),
		("decisions", None, "Use React for frontend"),
	])
	stamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
	items[0].id = "00000000-0000-0000-0000-000000000001"
	items[1].id = "00000000-0000-0000-0000-000000000002"
	for item in items:
		item.updated_at = stamp
	db.commit()
	assert retrieve_relevant_memory(db, user.id, "React frontend") == [items[0]]


@pytest.mark.parametrize(("name", "older", "newer"), [
	("database", "PostgreSQL", "Postgres"),
	("frontend", "React", "React.js"),
	("programming_language", "JavaScript", "JS"),
])
def test_whole_value_technology_aliases_are_deduplicated(db: Session, name, older, newer):
	user, items = _seed_ranked_memory(db, [
		("project", name, older), ("project", name.upper(), newer),
	])
	assert retrieve_relevant_memory(db, user.id, name, limit=5) == [items[1]]


def test_plain_preference_case_and_spaces_are_safe_to_collapse(db: Session):
	user, items = _seed_ranked_memory(db, [
		("preferences", "response_style", "Brief Answers"),
		("preferences", "REPORT_STYLE", "brief   answers"),
	])
	assert retrieve_relevant_memory(db, user.id, "response style", limit=5) == [items[0]]


def test_case_sensitive_and_versioned_values_keep_distinct_legacy_rows(db: Session):
	user, items = _seed_ranked_memory(db, [
		("project", "frontend", "React"),
		("project", "FRONTEND", "React Native"),
		("project", "Frontend", "React 19"),
		("project", "programming_language", "Java"),
		("project", "PROGRAMMING_LANGUAGE", "JavaScript"),
		("preferences", "language", "C"),
		("preferences", "LANGUAGE", "c"),
		("preferences", "Language", "C++"),
	])
	assert {item.id for item in retrieve_relevant_memory(
		db, user.id, "frontend programming language React Java JavaScript", limit=20)} == {
		item.id for item in items}


def test_unsafe_legacy_record_is_filtered_before_deduplication(db: Session):
	user, items = _seed_ranked_memory(db, [
		("decisions", None, {"database": "PostgreSQL", "password": "test-secret"}),
		("project", "database", "Postgres"),
	])
	assert retrieve_relevant_memory(db, user.id, "database PostgreSQL") == [items[1]]


def test_m50_semantic_variants_only_collapse_when_deterministically_equal(db: Session):
	user, items = _seed_ranked_memory(db, [
		("decisions", None, "Use React for frontend"),
		("decisions", None, "Use  React for frontend"),
		("decisions", None, "Use React for frontend."),
		("decisions", None, "Use React for the frontend"),
		("project", "language", "JavaScript"),
		("project", "database", "PostgreSQL"),
		("project", "backend", "FastAPI"),
		("project", "deployment", "Docker"),
	])
	assert retrieve_relevant_memory(db, user.id,
		"React frontend JavaScript PostgreSQL FastAPI Docker") == [
		items[index] for index in (3, 2, 1, 7, 6)]


def test_structured_json_key_order_is_ignored_but_types_and_array_order_are_not(db: Session):
	user, items = _seed_ranked_memory(db, [
		("decisions", None, {"config": {"count": 1, "enabled": True}, "steps": ["build", "test"]}),
		("decisions", None, {"steps": ["build", "test"], "config": {"enabled": True, "count": 1}}),
		("decisions", None, {"config": {"count": True, "enabled": 1}, "steps": ["build", "test"]}),
		("decisions", None, {"config": {"count": 1, "enabled": True}, "steps": ["test", "build"]}),
	])
	assert retrieve_relevant_memory(db, user.id, "config steps", limit=5) == [items[3], items[2], items[1]]


@pytest.mark.parametrize(("left", "right", "query"), [
	(("decisions", None, "Use Docker"), ("decisions", None, "Do not use Docker"), "Docker"),
	(("project", "frontend", "React"), ("project", "frontend_framework", "React Native"), "frontend"),
	(("project", "language", "Java"), ("project", "language_variant", "JavaScript"), "language"),
	(("project", "language", "Python 2"), ("project", "language_variant", "Python 3"), "language"),
	(("project", "local_database", "SQLite"), ("project", "production_database", "PostgreSQL"), "database"),
	(("preferences", "response_style", "brief answers"),
		("preferences", "architecture_response_style", "detailed answers for architecture"), "answers"),
	(("project", "project_a_frontend", "React"), ("project", "project_b_frontend", "React"), "frontend"),
	(("project", "language", "C"), ("project", "language_variant", "C++"), "language"),
	(("project", "language", "C"), ("project", "language_variant", "C#"), "language"),
	(("project", "path", "/Project/Readme"), ("project", "other_path", "/project/readme"), "path"),
	(("project", "certainty", "Uses Docker"), ("project", "other_certainty", "May use Docker"), "Docker"),
	(("project", "database", "Postgres"), ("preferences", "database", "Postgres"), "database"),
])
def test_distinct_memory_meanings_remain_separate(db: Session, left, right, query):
	user, items = _seed_ranked_memory(db, [left, right])
	assert {item.id for item in retrieve_relevant_memory(db, user.id, query)} == {item.id for item in items}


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
