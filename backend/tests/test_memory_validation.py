import asyncio
import json

import pytest
from sqlalchemy import select

from app.chat.memory import read_user_memory, upsert_preference_memory
from app.core.database import SessionLocal
from app.core.models import StructuredMemoryItem
from app.generation import generation_worker


def parse(patch):
	return generation_worker._parse_memory_patch(json.dumps(patch, ensure_ascii=False))


def test_invalid_facts_are_dropped_without_stringifying_null_or_objects():
	assert parse({
		"project": {"valid": 0, "null": None, "blank": "  ", "nested": {"x": None}, "bool": False},
		"preferences": {"": "bad", " Language ": " Русский ", "list": [1, True]},
		"decisions": [None, "  ", {"decision": "Keep"}, 0],
	}) == {
		"project": {"valid": 0, "bool": False},
		"preferences": {"language": " Русский ", "list": [1, True]},
		"decisions": [{"decision": "Keep"}, 0],
	}


@pytest.mark.parametrize("patch", [
	None,
	[],
	{"project": {}, "preferences": {}},
	{"project": {}, "preferences": {}, "decisions": [], "unknown": {}},
])
def test_invalid_top_level_patch_is_rejected(patch):
	with pytest.raises(ValueError):
		parse(patch)


def test_malformed_category_is_dropped_but_other_categories_survive():
	assert parse({"project": [], "preferences": {"Language": "ru"}, "decisions": ["Keep"]}) == {
		"project": {}, "preferences": {"language": "ru"}, "decisions": ["Keep"],
	}


def test_preference_aliases_case_duplicates_and_conflicts():
	assert parse({"project": {}, "preferences": {
		" Language ": "ru", "LANGUAGE": "ru", "report_style": "brief", "REPORT_STYLE": "brief",
		"tone": "formal", " TONE ": "casual",
	}, "decisions": []}) == {
		"project": {}, "preferences": {"language": "ru", "response_style": "brief"}, "decisions": [],
	}
	assert parse({"project": {}, "preferences": {"flag": 0, "FLAG": False}, "decisions": []}) == {
		"project": {}, "preferences": {}, "decisions": [],
	}


def test_length_depth_and_fact_count_limits():
	assert parse({"project": {"k" * 64: "v" * 512}, "preferences": {}, "decisions": ["d" * 512]}) == {
		"project": {"k" * 64: "v" * 512}, "preferences": {}, "decisions": ["d" * 512],
	}
	assert parse({"project": {"k" * 65: "x", "too_long": "v" * 513,
		"deep": {"a": {"b": {"c": {"d": "x"}}}},
		"oversized": {"a": ["x" * 512] * 5}},
		"preferences": {}, "decisions": ["d" * 513]}) == {"project": {}, "preferences": {}, "decisions": []}
	with pytest.raises(ValueError):
		parse({"project": {str(i): "v" for i in range(21)}, "preferences": {}, "decisions": []})
	assert len(parse({"project": {str(i): "v" for i in range(20)}, "preferences": {}, "decisions": []})["project"]) == 20


def test_legacy_preference_case_is_updated_without_new_row(authenticated_client):
	user_id = authenticated_client.get("/api/auth/me").json()["user"]["id"]
	with SessionLocal() as db:
		old = StructuredMemoryItem(user_id=user_id, category="preferences", name="LANGUAGE", value="en")
		db.add(old)
		db.commit()
		old_id = old.id
	with SessionLocal() as db:
		assert upsert_preference_memory(db, user_id, " language ", "ru").id == old_id
	with SessionLocal() as fresh:
		assert read_user_memory(fresh, user_id)["preferences"] == {"LANGUAGE": "ru"}
		assert len(list(fresh.scalars(select(StructuredMemoryItem).where(
			StructuredMemoryItem.user_id == user_id, StructuredMemoryItem.category == "preferences",
		)))) == 1


def test_ambiguous_legacy_preference_is_not_modified(authenticated_client):
	user_id = authenticated_client.get("/api/auth/me").json()["user"]["id"]
	with SessionLocal() as db:
		db.add_all([
			StructuredMemoryItem(user_id=user_id, category="preferences", name="language", value="en"),
			StructuredMemoryItem(user_id=user_id, category="preferences", name="LANGUAGE", value="fr"),
		])
		db.commit()
		with pytest.raises(ValueError):
			upsert_preference_memory(db, user_id, "Language", "ru")
	with SessionLocal() as fresh:
		assert read_user_memory(fresh, user_id)["preferences"] == {"language": "en", "LANGUAGE": "fr"}


def test_fully_invalid_patch_does_not_write(authenticated_client, monkeypatch):
	user_id = authenticated_client.get("/api/auth/me").json()["user"]["id"]
	async def extracted(*_args, **_kwargs):
		return generation_worker._parse_memory_patch(json.dumps({
			"project": {"bad": None}, "preferences": {" ": "v"}, "decisions": [None],
		}))
	monkeypatch.setattr(generation_worker, "_extract_memory_patch", extracted)
	asyncio.run(generation_worker._extract_and_store_memory(user_id, "Запомни решение"))
	with SessionLocal() as fresh:
		assert read_user_memory(fresh, user_id) == {"project": {}, "preferences": {}, "decisions": []}


def test_mixed_patch_persists_valid_facts_and_skips_ambiguous_legacy_key(authenticated_client, monkeypatch):
	user_id = authenticated_client.get("/api/auth/me").json()["user"]["id"]
	with SessionLocal() as db:
		db.add_all([
			StructuredMemoryItem(user_id=user_id, category="preferences", name="language", value="en"),
			StructuredMemoryItem(user_id=user_id, category="preferences", name="LANGUAGE", value="fr"),
		])
		db.commit()
	async def extracted(*_args, **_kwargs):
		return generation_worker._parse_memory_patch(json.dumps({
			"project": {"database": "SQLite", "invalid": None},
			"preferences": {"language": "ru", "tone": "formal"},
			"decisions": ["Keep SQLite", None],
		}))
	monkeypatch.setattr(generation_worker, "_extract_memory_patch", extracted)
	asyncio.run(generation_worker._extract_and_store_memory(user_id, "Запомни решение"))
	with SessionLocal() as fresh:
		assert read_user_memory(fresh, user_id) == {
			"project": {"database": "SQLite"},
			"preferences": {"language": "en", "LANGUAGE": "fr", "tone": "formal"},
			"decisions": ["Keep SQLite"],
		}
