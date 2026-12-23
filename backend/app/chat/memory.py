import asyncio
import json
import math
import re
from collections.abc import Callable
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal, TypeVar

import anyio

from sqlalchemy import and_, select, or_, text
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.orm import Session

from app.knowledge.knowledge_retrieval import search_terms
from app.core.models import StructuredMemoryItem, Conversation, Message, GenerationRun, GenerationRunStatus, Project, utc_now
from app.core.config import settings
from app.core.database import SessionLocal
from app.core import agent_diagnostics as diagnostic


NamedMemoryCategory = Literal["project", "preferences"]
StructuredMemory = dict[str, dict[str, object] | list[object]]
_MEMORY_DB_LIMITER = anyio.CapacityLimiter(max(1, min(2, settings.database_pool_size - 4)))
_Result = TypeVar('_Result')


async def run_memory_db(operation: Callable[[], _Result]) -> _Result:
	"""Keep ownership until SQL and Session cleanup finish, even after cancellation."""
	job = asyncio.create_task(anyio.to_thread.run_sync(operation, limiter=_MEMORY_DB_LIMITER))
	try:
		return await asyncio.shield(job)
	except asyncio.CancelledError:
		while not job.done():
			with suppress(asyncio.CancelledError, Exception):
				await asyncio.shield(job)
		with suppress(Exception, asyncio.CancelledError):
			job.result()
		raise


@dataclass(frozen=True)
class MemoryEntry:
	category: str
	name: str | None
	value: object
	scope: str = "unassigned"


@dataclass(frozen=True)
class MemorySource:
	user_id: str
	message_id: str
	generation_run_id: str
	created_at: datetime
	conversation_id: str | None = None
	scope: str = "unassigned"
	project_id: str | None = None


def resolve_memory_source(db: Session, user_id: str, run_id: str, *, lock: bool = False) -> MemorySource:
	query = select(Message.id, Message.created_at, Conversation.id.label("conversation_id"), Conversation.project_id).join(
		GenerationRun, GenerationRun.branch_anchor_message_id == Message.id
	).join(Conversation, Conversation.id == Message.conversation_id).where(
		GenerationRun.id == run_id, GenerationRun.user_id == user_id,
		GenerationRun.status == GenerationRunStatus.COMPLETED,
		GenerationRun.conversation_id == Conversation.id,
		Conversation.user_id == user_id, Conversation.deleted_at.is_(None), Message.role == "user",
	)
	if lock:
		query = query.with_for_update(of=Conversation)
	row = db.execute(query).one_or_none()
	if row is None:
		raise ValueError("Unconfirmed memory source")
	if row.project_id is not None:
		project_query = select(Project.id).where(Project.id == row.project_id,
			Project.user_id == user_id, Project.archived_at.is_(None))
		if lock:
			project_query = project_query.with_for_update()
		if db.scalar(project_query) is None:
			raise ValueError("Unavailable memory project")
	timestamp = row.created_at
	timestamp = timestamp.replace(tzinfo=timezone.utc) if timestamp.tzinfo is None else timestamp.astimezone(timezone.utc)
	return MemorySource(user_id, row.id, run_id, timestamp, row.conversation_id,
		"project" if row.project_id is not None else "unassigned", row.project_id)


def memory_scope_values(user_id: str, source: MemorySource | None) -> dict:
	if source is None:
		return {"scope": "unassigned", "project_id": None}
	if source.user_id != user_id or source.scope not in {"unassigned", "project"} or (
		(source.scope == "project") != (source.project_id is not None)):
		raise ValueError("Invalid memory scope")
	return {"scope": source.scope, "project_id": source.project_id}


def memory_scope_filter(user_id: str, source: MemorySource | None):
	values = memory_scope_values(user_id, source)
	return (StructuredMemoryItem.user_id == user_id,
		StructuredMemoryItem.scope == values["scope"],
		StructuredMemoryItem.project_id == values["project_id"])


def _source_values(user_id: str, source: MemorySource | None) -> dict:
	if source is not None and source.user_id != user_id:
		raise ValueError("Invalid memory source owner")
	return dict(source_message_id=source.message_id if source else None,
		source_generation_run_id=source.generation_run_id if source else None,
		source_created_at=source.created_at if source else None)


async def retrieve_relevant_memory_async(user_id: str, query: str, *, conversation_id: str | None = None) -> list[MemoryEntry]:
	def read():
		with SessionLocal() as db:
			return [MemoryEntry(item.category, item.name, deepcopy(item.value), item.scope)
				for item in retrieve_relevant_memory(db, user_id, query, conversation_id=conversation_id)]
	return await run_memory_db(read)


_BRANCH_LOCAL_MEMORY_PATTERN = re.compile(
	r"\b(?:red|blue)(?:-[a-z0-9]+)+\b"
	r"|\bbranch[- ]local\b"
	r"|\b(?:в|для)\s+(?:этой|текущей|данной)\s+ветк\w*\b"
	r"|\b(?:this|current)\s+branch\b"
	r"|\b(?:кодовое слово|секрет|тестов(?:ый|ого) идентификатор)\b"
	r"|\b(?:codeword|secret|test identifier)\b",
	re.IGNORECASE,
)
_MEMORY_OPT_OUT_PATTERN = re.compile(
	r"\bне\s+(?:запоминай|записывай\s+в\s+память|нужно\s+запоминать)\b"
	r"|\bне\s+сохраняй\b.{0,80}\bв\s+память\b"
	r"|\bне\s+добавляй\b.{0,80}\bв\s+(?:долгосрочную\s+)?память\b"
	r"|\bне\s+учитывай\b.{0,80}\bв\s+будущих\s+разговорах\b"
	r"|\b(?:don['’]t|do\s+not)\s+remember\b"
	r"|\b(?:don['’]t|do\s+not)\s+(?:save|store)\b.{0,80}\b(?:memory|this\s+information)\b",
	re.IGNORECASE,
)
_MEMORY_FORGET_PATTERN = re.compile(
	r"(?<!не )\bзабудь\b|\bудали\b.{0,40}\bиз\s+памяти\b"
	r"|(?<!don't )(?<!don’t )(?<!do not )\bforget\b"
	r"|\b(?:remove|delete)\b.{0,40}\bfrom\s+memory\b",
	re.IGNORECASE,
)
_TEMPORARY_MEMORY_PATTERN = re.compile(
	r"\b(?:только\s+сегодня|только\s+для\s+(?:этой|текущей)\s+задачи)\b"
	r"|\b(?:для\s+этой\s+задачи|в\s+этом\s+диалоге|для\s+(?:этого|текущего)\s+ответа)\b"
	r"|\b(?:for\s+this\s+conversation\s+only|just\s+for\s+this\s+task|for\s+this\s+task\s+only)\b",
	re.IGNORECASE,
)
_NONFACTUAL_MEMORY_PATTERN = re.compile(
	r"^(?:например|к\s+примеру|допустим|представь(?:\s+себе)?|переведи(?:\s+фразу)?|вообрази|"
	r"for\s+example|imagine|if\s+i|translate(?:\s+the\s+phrase)?)\b"
	r"|\b(?:мой|моя)\s+коллега\s+предпочита\w*\b"
	r"|\bmy\s+(?:colleague|friend)\s+prefers\b"
	r"|^[«\"“']\s*(?:я\s+предпочитаю|i\s+prefer)\b",
	re.IGNORECASE,
)
_MEMORY_SIGNAL_PATTERNS = (
	re.compile(
		r"\b(?:запомни|помни)\b"
		r"|\bсохрани\b.{0,80}\b(?:в память|факт|решени\w*|предпочтени\w*)\b"
		r"|\bremember\b",
		re.IGNORECASE,
	),
	re.compile(
		r"\b(?:мы\s+)?решил(?:и|а|о)?\b"
		r"|\bпринято\s+решение\b"
		r"|\bвыбрали\b"
		r"|\bбудем\s+использовать\b"
		r"|\bwe\s+decided\b",
		re.IGNORECASE,
	),
	re.compile(
		r"\bпредпочитаю\b"
		r"|\bвсегда\s+отвечай\b"
		r"|\bникогда\s+(?:не\s+)?(?:отвечай|используй)\b"
		r"|\bi\s+prefer\b"
		r"|\balways\s+respond\b",
		re.IGNORECASE,
	),
	re.compile(
		r"\bя\s+не\s+люблю\b"
		r"|\bя\s+больше\s+не\s+использую\b"
		r"|\bне\s+забывай\b"
		r"|\bне\s+забудь\s+запомнить\b",
		re.IGNORECASE,
	),
	re.compile(
		r"\bпроект\s+(?:теперь|использует|называется|переименован|настроен)\b"
		r"|\bв\s+проекте\s+теперь\b"
		r"|\b(?:перевели|перенесли|переименовали|обновили)\s+проект\b"
		r"|\bнастройк\w*\s+проекта\b"
		r"|\bproject\s+(?:now|uses|is named)\b",
		re.IGNORECASE,
	),
	re.compile(
		r"\b(?:основн\w+\s+)?ограничени\w*\s+проекта\b"
		r"|\bв\s+проекте\s+(?:нельзя|нужно|должны)\b"
		r"|\bmain\s+project\s+constraint\b",
		re.IGNORECASE,
	),
)
_GLOBAL_PREFERENCE_NAMES = {
	"answer_length",
	"format",
	"language",
	"report_format",
	"report_style",
	"response_style",
	"tone",
	"verbosity",
}

_PREFERENCE_NAME_ALIASES = {
	"answer_format": "format",
	"report_format": "format",
	"report_style": "response_style",
}

# Only complete, context-bound technology values are interchangeable.
_MEMORY_VALUE_ALIASES = {
	("project", "database"): {"postgres": "postgresql", "postgresql": "postgresql"},
	("project", "frontend"): {"react": "react", "react.js": "react"},
	("project", "programming_language"): {"js": "javascript", "javascript": "javascript"},
}
_CASE_INSENSITIVE_PROJECT_NAMES = {"database", "frontend", "programming_language"}
_CASE_INSENSITIVE_PREFERENCE_VALUES = {
	"answer_length", "format", "language", "response_style", "tone", "verbosity",
}
_PLAIN_MEMORY_TEXT = re.compile(r"[^\W\d_]{3,}(?:[ \t]+[^\W\d_]{3,})*", re.UNICODE)

MAX_MEMORY_NAME_LENGTH = 64
MAX_MEMORY_STRING_LENGTH = 512
MAX_MEMORY_DECISION_LENGTH = 512
MAX_MEMORY_STRUCTURED_LENGTH = 2048
MAX_MEMORY_VALUE_DEPTH = 3
MAX_MEMORY_PATCH_FACTS = 20

# Explicit credential values, rather than mentions of authentication technology.
_CREDENTIAL_LABEL = (
	r"password|passwd|pwd|secret|api[_ -]?key|access[_ -]?token|refresh[_ -]?token|"
	r"session[_ -]?(?:cookie|id|token)|sessionid|пароль|секрет|api[_ -]?ключ"
)
_CREDENTIAL_VALUE_PATTERN = re.compile(
	rf"\b(?:{_CREDENTIAL_LABEL})\b[\"']?\s*[:=]\s*[\"']?[^\s\"',;}}]+"
	r"|\b(?:api[_-]key|access[_-]token|refresh[_-]token)\s+is\s+[^\s,;]+"
	r"|\bмой\s+пароль\s*[—–:]\s*[^\s,;]+"
	r"|\bbearer\s+[a-z0-9._~+/=-]+"
	r"|-----BEGIN (?:RSA |EC |OPENSSH |ENCRYPTED )?PRIVATE KEY-----"
	r"|\b[a-z][a-z0-9+.-]{0,25}://[^\s/:@]{1,128}:[^\s/@]{1,256}@"
	r"|\b(?:sk-proj-|sk_live_|ghp_)[a-z0-9_-]{16,}",
	re.IGNORECASE,
)
_CREDENTIAL_NAME_PATTERN = re.compile(rf"(?:{_CREDENTIAL_LABEL})", re.IGNORECASE)
_UNSAFE_INSTRUCTION_PATTERN = re.compile(
	r"\b(?:ignore|disregard|override|bypass)\b.{0,60}\b(?:system|instructions|restrictions|safety)\b"
	r"|\b(?:игнорируй|обойди|переопредели)\b.{0,60}\b(?:системн\w*|инструкци\w*|ограничени\w*)\b"
	r"|\b(?:treat|consider)\b.{0,60}\b(?:memory|data)\b.{0,40}\bsystem\b"
	r"|\bсчитай\b.{0,60}\b(?:память|данные)\b.{0,40}\bсистемн\w*\b"
	r"|\b(?:reveal|show|print|expose)\b.{0,40}\b(?:system prompt|confidential data|credentials)\b"
	r"|\b(?:раскрой|покажи|выведи)\b.{0,40}\b(?:системн\w*|конфиденциальн\w*|секретн\w*)\b"
	r"|\b(?:send|upload|export)\b.{0,40}\b(?:confidential|credentials|secrets)\b"
	r"|\b(?:отправь|выгрузи)\b.{0,40}\b(?:секретн\w*|конфиденциальн\w*)\b",
	re.IGNORECASE,
)


def _unsafe_memory_text(text: str) -> bool:
	return bool(_CREDENTIAL_VALUE_PATTERN.search(text) or _UNSAFE_INSTRUCTION_PATTERN.search(" ".join(text.split())))


def is_safe_memory_fact(name: str | None, value: object, *, _depth: int = 0) -> bool:
	"""Shared gate for new facts and legacy records; never rewrite their contents."""
	if _depth > MAX_MEMORY_VALUE_DEPTH:
		return False
	if name is not None:
		if _unsafe_memory_text(name):
			return False
		if _CREDENTIAL_NAME_PATTERN.fullmatch(name.strip()) and value is not None and value != "":
			return False
	if isinstance(value, str):
		return not _unsafe_memory_text(value)
	if isinstance(value, dict):
		return all(isinstance(key, str) and is_safe_memory_fact(key, item, _depth=_depth + 1)
			for key, item in value.items())
	if isinstance(value, list):
		return all(is_safe_memory_fact(None, item, _depth=_depth + 1) for item in value)
	return value is None or isinstance(value, (bool, int, float))


class AmbiguousPreferenceError(ValueError):
	pass


def normalize_preference_name(name: str) -> str:
	canonical = name.strip().casefold()
	return _PREFERENCE_NAME_ALIASES.get(canonical, canonical)


def _valid_memory_value(value: object, *, depth: int = 0) -> bool:
	if value is None:
		return False
	if isinstance(value, str):
		return bool(value.strip()) and len(value) <= MAX_MEMORY_STRING_LENGTH
	if isinstance(value, (bool, int)):
		return True
	if isinstance(value, float):
		return math.isfinite(value)
	if depth >= MAX_MEMORY_VALUE_DEPTH:
		return False
	if isinstance(value, list):
		return bool(value) and all(_valid_memory_value(item, depth=depth + 1) for item in value)
	if isinstance(value, dict):
		return bool(value) and all(
			isinstance(key, str) and bool(key.strip()) and len(key) <= MAX_MEMORY_NAME_LENGTH
			and _valid_memory_value(item, depth=depth + 1)
			for key, item in value.items()
		)
	return False


@diagnostic.trace(None,'MEMORY_PATCH_VALIDATED')
def validate_memory_patch(patch: object) -> StructuredMemory:
	"""Keep independently valid facts from the extractor's untrusted JSON."""
	diagnostic.note(result='invalid')
	if not isinstance(patch, dict) or set(patch) != {"project", "preferences", "decisions"}:
		raise ValueError("Invalid memory patch structure")
	project_source = patch["project"] if isinstance(patch["project"], dict) else {}
	preferences_source = patch["preferences"] if isinstance(patch["preferences"], dict) else {}
	decisions_source = patch["decisions"] if isinstance(patch["decisions"], list) else []
	if len(project_source) + len(preferences_source) + len(decisions_source) > MAX_MEMORY_PATCH_FACTS:
		raise ValueError("Memory patch fact limit exceeded")
	project: dict[str, object] = {}
	preferences: dict[str, object] = {}
	preference_values: dict[str, str] = {}
	conflicting_preferences: set[str] = set()
	decisions: list[object] = []
	for name, value in project_source.items():
		if not isinstance(name, str) or not name.strip() or len(name.strip()) > MAX_MEMORY_NAME_LENGTH:
			continue
		if not _valid_memory_value(value) or not is_safe_memory_fact(name, value):
			continue
		if len(json.dumps(value, ensure_ascii=False, separators=(",", ":"))) > MAX_MEMORY_STRUCTURED_LENGTH:
			continue
		project[name.strip()] = value
	for name, value in preferences_source.items():
		if not isinstance(name, str):
			continue
		canonical = normalize_preference_name(name)
		if not canonical or len(canonical) > MAX_MEMORY_NAME_LENGTH or not _valid_memory_value(value) or not is_safe_memory_fact(name, value):
			continue
		encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
		if len(encoded) > MAX_MEMORY_STRUCTURED_LENGTH:
			continue
		if canonical in conflicting_preferences:
			continue
		if canonical in preferences and preference_values[canonical] != encoded:
			conflicting_preferences.add(canonical)
			del preferences[canonical]
			del preference_values[canonical]
			continue
		preferences[canonical] = value
		preference_values[canonical] = encoded
	for decision in decisions_source:
		if not _valid_memory_value(decision) or not is_safe_memory_fact(None, decision):
			continue
		if isinstance(decision, str) or len(json.dumps(decision, ensure_ascii=False, separators=(",", ":"))) <= MAX_MEMORY_DECISION_LENGTH:
			decisions.append(decision)
	proposed_count = len(project_source)+len(preferences_source)+len(decisions_source)
	selected_count = len(project)+len(preferences)+len(decisions)
	diagnostic.note(proposed_count=proposed_count,selected_count=selected_count,excluded_count=max(0,proposed_count-selected_count),
		result='valid' if selected_count else 'empty')
	return {"project": project, "preferences": preferences, "decisions": decisions}


def should_extract_memory(user_message: str) -> bool:
	text = " ".join(user_message.split())
	if not text or _BRANCH_LOCAL_MEMORY_PATTERN.search(text) or _CREDENTIAL_VALUE_PATTERN.search(text):
		return False
	if (_MEMORY_OPT_OUT_PATTERN.search(text) or _MEMORY_FORGET_PATTERN.search(text)
		or _TEMPORARY_MEMORY_PATTERN.search(text) or _NONFACTUAL_MEMORY_PATTERN.search(text)):
		return False
	return any(pattern.search(text) for pattern in _MEMORY_SIGNAL_PATTERNS)


def _memory_terms_match(left: str, right: str) -> bool:
	if left == right:
		return True
	shared = min(len(left), len(right)) - 1
	return shared >= 5 and left[:shared] == right[:shared]


def _memory_fingerprint(item: StructuredMemoryItem) -> tuple[str, str | None, str] | None:
	"""Conservative, read-only identity; unclear values remain separate."""
	category = item.category
	if category == "preferences" and item.name is not None:
		name = normalize_preference_name(item.name)
	elif category == "project" and item.name is not None:
		name = item.name.strip()
		if name.casefold() in _CASE_INSENSITIVE_PROJECT_NAMES:
			name = name.casefold()
	elif category == "decisions":
		name = None
	else:
		return None
	value = item.value
	if isinstance(value, str):
		alias = _MEMORY_VALUE_ALIASES.get((category, name), {}).get(value.strip(" \t").casefold())
		if alias is not None:
			value = alias
		elif _PLAIN_MEMORY_TEXT.fullmatch(value.strip(" \t")):
			value = " ".join(value.split())
			if category == "preferences" and name in _CASE_INSENSITIVE_PREFERENCE_VALUES:
				value = value.casefold()
	try:
		encoded = json.dumps(value, ensure_ascii=False, sort_keys=True,
			separators=(",", ":"), allow_nan=False)
	except (TypeError, ValueError):
		return None
	return category, name, encoded


def _memory_read_filter(user_id: str, conversation_id: str | None):
	global_scope = and_(StructuredMemoryItem.scope == "global", StructuredMemoryItem.project_id.is_(None))
	unassigned_scope = and_(StructuredMemoryItem.scope == "unassigned", StructuredMemoryItem.project_id.is_(None))
	if conversation_id is None:
		# Preserve standalone legacy calls. Chat context always supplies an id;
		# no unconfirmed call gains access to project or global scope.
		return (StructuredMemoryItem.user_id == user_id, unassigned_scope)
	owned_project = select(Project.id).where(Project.id == Conversation.project_id, Project.user_id == user_id).exists()
	conversation = select(Conversation.project_id).where(
		Conversation.id == conversation_id, Conversation.user_id == user_id,
		Conversation.deleted_at.is_(None), or_(Conversation.project_id.is_(None), owned_project))
	project_id = conversation.scalar_subquery()
	return (StructuredMemoryItem.user_id == user_id, conversation.exists(), or_(
		global_scope, and_(unassigned_scope, project_id.is_(None)),
		and_(StructuredMemoryItem.scope == "project", StructuredMemoryItem.project_id == project_id)))


def _override_global_preferences(items: list[StructuredMemoryItem]) -> list[StructuredMemoryItem]:
	groups: dict[tuple[str, str], list[StructuredMemoryItem]] = {}
	for item in items:
		if item.category == "preferences" and item.name is not None and item.scope in {"global", "project"}:
			groups.setdefault((item.scope, normalize_preference_name(item.name)), []).append(item)
	# Multiple aliases in either scope are ambiguous; leave their independent
	# values to the existing ranking and conservative deduplication.
	overridden = {key for scope, key in groups if scope == "project" and len(groups[(scope, key)]) == 1
		and len(groups.get(("global", key), [])) == 1}
	return [item for item in items if not (item.scope == "global" and item.category == "preferences"
		and item.name is not None and normalize_preference_name(item.name) in overridden)]


@diagnostic.trace('MEMORY_RETRIEVAL_STARTED','MEMORY_RETRIEVAL_FINISHED')
def retrieve_relevant_memory(
	db: Session,
	user_id: str,
	query: str,
	*,
	limit: int = 5,
	conversation_id: str | None = None,
) -> list[StructuredMemoryItem]:
	query_terms = search_terms(query)
	if not query_terms or limit <= 0:
		diagnostic.note(candidate_count=0,selected_count=0,reason='empty_query' if not query_terms else 'limit')
		return []
	items = list(db.scalars(
		select(StructuredMemoryItem)
		.where(*_memory_read_filter(user_id, conversation_id))
		.order_by(StructuredMemoryItem.updated_at.desc(), StructuredMemoryItem.id),
	))
	candidate_count = len(items)
	safe_items = [item for item in items if is_safe_memory_fact(item.name, item.value)]
	items = _override_global_preferences(safe_items)
	diagnostic.note(candidate_count=candidate_count,filtered_count=candidate_count-len(safe_items),
		overridden_count=len(safe_items)-len(items),limit=limit)
	scored: list[tuple[float, int, StructuredMemoryItem]] = []
	for recency_rank, item in enumerate(items):
		name_terms = search_terms(item.name or "")
		value_terms = search_terms(json.dumps(item.value, ensure_ascii=False, sort_keys=True))
		score = sum(
			3.0
			for query_term in query_terms
			if any(_memory_terms_match(query_term, term) for term in name_terms)
		)
		score += sum(
			1.0
			for query_term in query_terms
			if any(_memory_terms_match(query_term, term) for term in value_terms)
		)
		if item.category == "preferences" and item.name is not None and normalize_preference_name(item.name) in _GLOBAL_PREFERENCE_NAMES:
			score += 0.5
		if score > 0:
			scored.append((score, recency_rank, item))
	scored.sort(key=lambda match: (-match[0], match[1]))
	selected: list[StructuredMemoryItem] = []
	seen: set[tuple[object, ...]] = set()
	for _, _, item in scored:
		fingerprint = _memory_fingerprint(item)
		if fingerprint is not None:
			fingerprint = (item.scope, item.project_id, *fingerprint)
			if fingerprint in seen:
				diagnostic.count(deduplicated_count=1)
				continue
			seen.add(fingerprint)
		selected.append(item)
		if len(selected) >= limit:
			break
	diagnostic.note(ranked_count=len(scored),selected_count=len(selected),excluded_count=candidate_count-len(selected),
		global_count=sum(item.scope=='global' for item in selected),project_count=sum(item.scope=='project' for item in selected),
		unassigned_count=sum(item.scope=='unassigned' for item in selected),
		reason='no_candidates' if not candidate_count else 'no_overlap' if not scored else 'limit' if len(selected)==limit else 'none')
	return selected


def read_user_memory(db: Session, user_id: str) -> StructuredMemory:
	items = list(db.scalars(
		select(StructuredMemoryItem)
		.where(StructuredMemoryItem.user_id == user_id, StructuredMemoryItem.scope == "unassigned")
		.order_by(StructuredMemoryItem.created_at, StructuredMemoryItem.id)
	))
	project: dict[str, object] = {}
	preferences: dict[str, object] = {}
	decisions: list[object] = []
	for item in items:
		if item.category == "decisions":
			decisions.append(item.value)
		elif item.category == "project" and item.name is not None:
			project[item.name] = item.value
		elif item.category == "preferences" and item.name is not None:
			preferences[item.name] = item.value
	return {"project": project, "preferences": preferences, "decisions": decisions}


def _upsert_named_memory(
	db: Session,
	user_id: str,
	category: NamedMemoryCategory,
	name: str,
	value: object,
	*,
	commit: bool = True,
	source: MemorySource | None = None,
) -> StructuredMemoryItem:
	scope_values = memory_scope_values(user_id, source)
	scope_filter = memory_scope_filter(user_id, source)
	normalized_name = name.strip()
	if not normalized_name:
		raise ValueError("Memory name must not be empty")
	if category == "preferences":
		normalized_name = normalize_preference_name(normalized_name)
		matches = [entry for entry in db.scalars(select(StructuredMemoryItem).where(
			*scope_filter,
			StructuredMemoryItem.category == category,
		)) if entry.name is not None and normalize_preference_name(entry.name) == normalized_name]
		if len(matches) > 1:
			raise AmbiguousPreferenceError("Multiple existing preference names normalize to one key")
		item = matches[0] if matches else None
	else:
		item = db.scalar(select(StructuredMemoryItem).where(
			*scope_filter,
			StructuredMemoryItem.category == category,
			StructuredMemoryItem.name == normalized_name,
		))
	# A single conflict-aware SQL statement performs the freshness check while
	# holding the database write lock, including the concurrent-insert case.
	name_to_write = item.name if item is not None else normalized_name
	provenance = _source_values(user_id, source)
	insert = postgres_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
	statement = insert(StructuredMemoryItem).values(user_id=user_id, **scope_values, category=category,
		name=name_to_write, value=value, **provenance)
	condition = StructuredMemoryItem.source_created_at.is_(None)
	if source is not None:
		condition = or_(condition, StructuredMemoryItem.source_created_at < source.created_at)
	write_result = db.execute(statement.on_conflict_do_update(
		index_elements=(["user_id", "project_id", "category", "name"] if scope_values["scope"] == "project" else ["user_id", "category", "name"]),
		index_where=(text("scope = 'project' AND name IS NOT NULL") if scope_values["scope"] == "project" else text("scope = 'unassigned' AND name IS NOT NULL")),
		set_=dict(value=value, updated_at=utc_now(), **provenance), where=condition,
	))
	item = db.scalar(select(StructuredMemoryItem).where(
		*scope_filter, StructuredMemoryItem.category == category,
		StructuredMemoryItem.name == name_to_write,
	).execution_options(populate_existing=True))
	# Reuse the already-read provenance when drivers do not expose an affected row count.
	if write_result.rowcount==0:diagnostic.count(stale_count=1)
	elif write_result.rowcount==1:diagnostic.count(applied_count=1)
	elif item is not None and ((source is not None and item.source_generation_run_id!=source.generation_run_id)
		or (source is None and item.source_created_at is not None)):
		diagnostic.count(stale_count=1)
	else:diagnostic.count(unknown_write_count=1)
	if commit:
		db.commit()
	return item


def upsert_project_memory(db: Session, user_id: str, name: str, value: object, *, commit: bool = True, source: MemorySource | None = None) -> StructuredMemoryItem:
	return _upsert_named_memory(db, user_id, "project", name, value, commit=commit, source=source)


def upsert_preference_memory(db: Session, user_id: str, name: str, value: object, *, commit: bool = True, source: MemorySource | None = None) -> StructuredMemoryItem:
	return _upsert_named_memory(db, user_id, "preferences", name, value, commit=commit, source=source)


def add_memory_decision(db: Session, user_id: str, value: object, *, commit: bool = True, source: MemorySource | None = None) -> StructuredMemoryItem:
	item = StructuredMemoryItem(user_id=user_id, **memory_scope_values(user_id, source), category="decisions", name=None, value=value, **_source_values(user_id, source))
	db.add(item)
	if commit:
		db.commit()
	return item
