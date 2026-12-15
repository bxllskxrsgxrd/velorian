from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.models import Message


def _message_parent_ids(messages: list[Message]) -> dict[str, str | None]:
	parent_ids: dict[str, str | None] = {}
	group_parent_ids: dict[str, str | None] = {}
	previous_assistant_id: str | None = None
	for message in messages:
		if message.role == "user":
			group_id = message.branch_group_id or message.id
			if message.reply_to_id is not None:
				parent_id = message.reply_to_id
			elif group_id in group_parent_ids:
				parent_id = group_parent_ids[group_id]
			else:
				parent_id = previous_assistant_id
			group_parent_ids.setdefault(group_id, parent_id)
			parent_ids[message.id] = parent_id
		else:
			parent_ids[message.id] = message.reply_to_id
			previous_assistant_id = message.id
	return parent_ids


def _active_branch_messages(messages: list[Message]) -> list[Message]:
	messages_by_id = {message.id: message for message in messages}
	parent_ids = _message_parent_ids(messages)
	visibility: dict[str, bool] = {}

	def is_visible(message_id: str, visiting: set[str] | None = None) -> bool:
		if message_id in visibility:
			return visibility[message_id]
		message = messages_by_id.get(message_id)
		if message is None:
			return False
		if message.role == "user" and not message.is_active:
			visibility[message_id] = False
			return False
		visiting = visiting or set()
		if message_id in visiting:
			return False
		parent_id = parent_ids.get(message_id)
		if parent_id is None:
			visibility[message_id] = True
			return True
		visiting.add(message_id)
		result = is_visible(parent_id, visiting)
		visiting.remove(message_id)
		visibility[message_id] = result
		return result

	return [message for message in messages if is_visible(message.id)]


def _message_path(messages: list[Message], message_id: str) -> list[Message]:
	messages_by_id = {message.id: message for message in messages}
	parent_ids = _message_parent_ids(messages)
	path: list[Message] = []
	seen: set[str] = set()
	current_id: str | None = message_id
	while current_id is not None and current_id not in seen:
		seen.add(current_id)
		message = messages_by_id.get(current_id)
		if message is None:
			break
		path.append(message)
		current_id = parent_ids.get(current_id)
	path.reverse()
	return path


def select_branch_variant(db: Session, conversation_id: str, branch_group_id: str, active_id: str | None) -> None:
	variants = db.scalars(
		select(Message).where(
			Message.conversation_id == conversation_id,
			Message.role == "user",
			or_(Message.branch_group_id == branch_group_id, Message.id == branch_group_id),
		)
	).all()
	for variant in variants:
		variant.is_active = variant.id == active_id
