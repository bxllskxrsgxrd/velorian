"""Bounded read aggregation; source order is never causal evidence or authorization."""
import base64
import hashlib
import heapq
import json
from datetime import datetime, timezone

from sqlalchemy.exc import SQLAlchemyError
from app.core.config import settings
from app.core.errors import AppError
from app.core.event_contracts import serialize_event
from app.core.models import utc_now
from app.generation import timeline_jsonl, timeline_sql
from app.generation.timeline_models import Completeness, SourceInfo, TimelineEntry, TimelineResponse

MAX_ENTRIES = 1024
MAX_RESPONSE_BYTES = 512 * 1024


def _encoded(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def _cursor(value, run_id):
    if value is None:
        return utc_now(), 0, None
    try:
        if len(value) > 1024:
            raise ValueError()
        data = json.loads(base64.b64decode(value.encode("ascii"), altchars=b"-_", validate=True))
        if type(data) is not dict or set(data) != {"v", "run", "at", "offset", "view"} or type(data["v"]) is not int or data["v"] != 1 or data["run"] != run_id:
            raise ValueError()
        if type(data["offset"]) is not int or not 0 <= data["offset"] <= MAX_ENTRIES:
            raise ValueError()
        if type(data["view"]) is not str or len(data["view"]) != 64 or any(c not in "0123456789abcdef" for c in data["view"]):
            raise ValueError()
        at = datetime.fromisoformat(data["at"])
        if at.tzinfo is None or at > utc_now():
            raise ValueError()
        return at.astimezone(timezone.utc), data["offset"], data["view"]
    except (ValueError, TypeError, KeyError, UnicodeError, RecursionError, OverflowError):
        raise AppError(422, "TIMELINE_CURSOR_INVALID", "Некорректный курсор Timeline") from None


def _linked(event, run, root_unique):
    if event.category == "security" or event.user_id not in {None, run.user_id}:
        return False
    if event.conversation_id not in {None, run.conversation_id}:
        return False
    if event.generation_run_id is not None:
        return (event.generation_run_id == run.id and event.user_id == run.user_id and
                (run.diagnostic_correlation_id is None or event.correlation_id in {None, run.diagnostic_correlation_id}))
    if not root_unique or event.correlation_id != run.diagnostic_correlation_id:
        return False
    if run.origin_request_id is not None and event.request_id != run.origin_request_id:
        return False
    if run.origin_instance_id is not None and event.instance_id not in {None, run.origin_instance_id}:
        return False
    if event.user_id == run.user_id:
        return True
    # An unbound HTTP origin is provable only by the whole persisted origin tuple.
    return (run.origin_request_id is not None and run.origin_instance_id is not None and
            event.request_id == run.origin_request_id and event.instance_id == run.origin_instance_id)


def _order(entries):
    by_id = {entry.event.event_id: entry.id for entry in entries if entry.kind == "event"}
    nodes = {entry.id: entry for entry in entries}
    children, indegree, missing = {}, {entry.id: 0 for entry in entries}, False
    for entry in entries:
        parent = entry.event.parent_event_id
        if parent is None:
            continue
        if parent not in by_id:
            missing = True
            continue
        children.setdefault(by_id[parent], []).append(entry.id)
        indegree[entry.id] += 1
        entry.ordering_evidence = ["parent_event_id"]
        previous, current = nodes[by_id[parent]].event, entry.event
        scope = ("instance_id", "request_id", "generation_run_id", "usage_event_id")
        if (previous.instance_id is not None and previous.request_id is not None and
            previous.sequence is not None and current.sequence == previous.sequence + 1 and
            all(getattr(previous, key) == getattr(current, key) for key in scope)):
            entry.ordering_evidence.append("local_sequence")
    def key(ident):
        event = nodes[ident].event
        # Sequence cannot distinguish independent spans sharing request/instance IDs.
        # Verified parent edges dominate; UTC and immutable identity are presentation ties only.
        return event.created_at, event.instance_id or "", event.request_id or "", event.usage_event_id or "", ident
    ready = [(key(ident), ident) for ident, count in indegree.items() if count == 0]
    heapq.heapify(ready)
    result = []
    while ready:
        _, ident = heapq.heappop(ready)
        result.append(nodes[ident])
        for child in children.get(ident, ()):
            indegree[child] -= 1
            if indegree[child] == 0:
                heapq.heappush(ready, (key(child), child))
    cycle = len(result) != len(entries)
    if cycle:
        emitted = {entry.id for entry in result}
        for ident in sorted(nodes.keys() - emitted, key=key):
            nodes[ident].ordering_evidence = []
            result.append(nodes[ident])
    return result, missing, cycle


def read_timeline(db, run_id: str, *, page_size: int = 50, cursor: str | None = None):
    from app.core.observability import _event_policy
    policy = _event_policy()
    at, offset, prior_view = _cursor(cursor, run_id)
    try:
        run = timeline_sql.load_run(db, run_id, policy)
        if run is None:
            raise AppError(404, "GENERATION_NOT_FOUND", "Генерация не найдена")
        root_unique = timeline_sql.unique_root(db, run)
    except (SQLAlchemyError, ValueError, TypeError, LookupError):
        raise AppError(503, "TIMELINE_UNAVAILABLE", "Не удалось проверить источник Timeline") from None
    sources, merged, conflict, rejected = {}, {}, False, set()
    def include(event):
        return event.created_at <= at and _linked(event, run, root_unique)
    def add(events, source, kind):
        nonlocal conflict
        for event in events:
            if not include(event):
                continue
            ident = ("event:" if kind == "event" else "usage:") + event.event_id
            if ident in rejected:
                continue
            if ident in merged:
                if serialize_event(merged[ident].event, policy=policy) == serialize_event(event, policy=policy):
                    merged[ident].sources = sorted(set(merged[ident].sources + [source]))
                else:
                    conflict = True  # SQL is read first; conflicting JSONL cannot overwrite it.
                    if "activity" not in merged[ident].sources:
                        # Two contradictory file copies have no canonical winner. Never
                        # let physical file/line order choose the purported event fact.
                        merged.pop(ident)
                        rejected.add(ident)
                continue
            merged[ident] = TimelineEntry(id=ident, kind=kind, sources=[source],
                link="direct_run" if event.generation_run_id is not None else "operation_root", event=event)
    for source, reader, kind in (("activity", timeline_sql.activity_events, "event"), ("ai_usage", timeline_sql.usage_events, "usage_receipt")):
        try:
            events, sources[source] = reader(db, run, root_unique, at, policy)
            add(events, source, kind)
        except (SQLAlchemyError, ValueError, TypeError):
            sources[source] = SourceInfo(state="unavailable")
            try: db.rollback()
            except SQLAlchemyError: pass
    events, sources["jsonl"] = timeline_jsonl.read_window(settings.observability_log_path,
        settings.observability_log_backup_count, policy, include)
    add(events, "jsonl", "event")
    ordered, missing, cycle = _order(list(merged.values()))
    truncated = len(ordered) > MAX_ENTRIES
    ordered = ordered[:MAX_ENTRIES]
    # Hash only this authorized view, not unrelated log bytes/paths. This is snapshot
    # validation, not an authorization token or a claim that the lossy sources are complete.
    view = hashlib.sha256(_encoded({"run": run.model_dump(mode="json"),
        "entries": [entry.model_dump(mode="json") for entry in ordered]}).encode()).hexdigest()
    if prior_view is not None and (view != prior_view or offset > len(ordered)):
        raise AppError(409, "TIMELINE_CHANGED", "Timeline изменилась; обновите список с первой страницы")
    reasons = {"best_effort"}
    if run.status in {"queued", "running"}: reasons.add("run_active")
    if run.diagnostic_correlation_id is None: reasons.add("origin_unknown")
    elif not root_unique: reasons.add("ambiguous_root")
    if any(source.state != "available" for source in sources.values()): reasons.add("source_unavailable")
    if truncated or any(source.truncated for source in sources.values()): reasons.add("read_limit")
    if any(source.invalid_records for source in sources.values()): reasons.add("invalid_records")
    if any(source.legacy_records for source in sources.values()): reasons.add("legacy_records")
    if missing: reasons.add("missing_parent")
    if cycle: reasons.add("parent_cycle")
    if conflict: reasons.add("event_conflict")
    partial = bool(reasons - {"best_effort", "run_active", "origin_unknown"})
    response = TimelineResponse(run=run, entries=[], sources=sources,
        completeness=Completeness(state="partial" if partial else "unknown", reasons=sorted(reasons)),
        snapshot_at=at, view_id=view, next_cursor=None, has_more=False, causal_order=not cycle)
    for entry in ordered[offset:offset + page_size]:
        response.entries.append(entry)
        if len(_encoded(response.model_dump(mode="json")).encode()) > MAX_RESPONSE_BYTES - 2048:
            response.entries.pop()
            break
    next_offset = offset + len(response.entries)
    response.has_more = next_offset < len(ordered)
    if response.has_more:
        response.next_cursor = base64.urlsafe_b64encode(_encoded({"v": 1, "run": run_id, "at": at.isoformat(),
            "offset": next_offset, "view": view}).encode()).decode()
    return response.model_dump(mode="json")
