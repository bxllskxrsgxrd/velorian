from dataclasses import replace

import pytest

from app.chat import branch_summaries
from app.chat import chat_context
from app.core.database import SessionLocal
from app.core.errors import AppError
from app.core.models import BranchSummary, Message


EMPTY_REGISTRY = '<protected_facts_v1>{"v":1,"entities":[],"identifiers":[],"measurements":[]}</protected_facts_v1>'
FACT_REGISTRY = (
	'<protected_facts_v1>{"v":1,"entities":["Specimen"],"identifiers":["config.yml"],'
	'"measurements":[{"subject":"Specimen","values":["12 kg"]}]}</protected_facts_v1>'
)


@pytest.mark.parametrize(("stored_text", "context_text"), [
	("Earlier turns\n\n" + EMPTY_REGISTRY, "Earlier turns"),
	("Earlier turns\n\n" + FACT_REGISTRY, "Earlier turns\n\n" + FACT_REGISTRY),
	("Legacy summary", "Legacy summary"),
	("Earlier turns\n\n<protected_facts_v1>invalid</protected_facts_v1>",
	 "Earlier turns\n\n<protected_facts_v1>invalid</protected_facts_v1>"),
	("Earlier turns\n\n" + EMPTY_REGISTRY + "</protected_facts_v1>",
	 "Earlier turns\n\n" + EMPTY_REGISTRY + "</protected_facts_v1>"),
])
def test_context_omits_only_valid_empty_registry(authenticated_client, monkeypatch, stored_text, context_text):
	conversation_id = authenticated_client.post("/api/conversations", json={"title": "Summary budget"}).json()["conversation"]["id"]
	user_id = authenticated_client.get("/api/auth/me").json()["user"]["id"]
	with SessionLocal() as db:
		old_user = Message(conversation_id=conversation_id, role="user", content="Earlier question")
		db.add(old_user)
		db.flush()
		old_answer = Message(conversation_id=conversation_id, role="assistant", content="Earlier answer", reply_to_id=old_user.id)
		db.add(old_answer)
		db.flush()
		current = Message(conversation_id=conversation_id, role="user", content="Continue", reply_to_id=old_answer.id)
		db.add(current)
		db.flush()
		summary = BranchSummary(
			conversation_id=conversation_id,
			branch_anchor_message_id=current.id,
			summarized_through_message_id=old_answer.id,
			summary_text=stored_text,
		)
		db.add(summary)
		db.commit()
		expected = [
			{"role": "system", "content": chat_context.CHAT_PROMPT},
			{"role": "system", "content": branch_summaries.BRANCH_SUMMARY_CONTEXT_PREFIX + context_text},
			{"role": "user", "content": "Continue"},
		]
		budget = sum(chat_context.estimate_tokens(message["content"]) for message in expected)
		monkeypatch.setattr(chat_context, "settings", replace(chat_context.settings, chat_context_budget=budget))

		context, _, _, excluded = chat_context.build_chat_context(db, conversation_id, user_id, "Continue", current)

		assert context == expected
		assert excluded == []
		db.refresh(summary)
		assert summary.summary_text == stored_text
		# A nonempty registry must fit in full. Reducing the budget cannot silently drop facts.
		if FACT_REGISTRY in stored_text:
			monkeypatch.setattr(chat_context, "settings", replace(chat_context.settings, chat_context_budget=budget - 1))
			with pytest.raises(AppError) as error:
				chat_context.build_chat_context(db, conversation_id, user_id, "Continue", current)
			assert (error.value.status_code, error.value.code) == (413, "CONTEXT_TOO_LARGE")
