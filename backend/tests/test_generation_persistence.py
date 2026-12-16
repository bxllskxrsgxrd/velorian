import asyncio
import json
import sqlite3
from dataclasses import replace
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.core.database import SessionLocal, engine
from app.core.models import AIUsageEvent, Attachment, GenerationRun, GenerationRunStatus, Message
from app.core.observability import drain_observability_writes
from app.generation import generation_runs, generation_worker as worker
from app.providers import chat_providers
from test_independent_generations import _seed_generation, _spec, _run_worker


@pytest.mark.parametrize('mode', ['draft', 'terminal', 'uncertain', 'double', 'permanent', 'nonretryable'])
def test_write_failures_do_not_repeat_provider_or_lose_terminal_notification(authenticated_client, monkeypatch, mode, caplog):
    ids = _seed_generation(authenticated_client)
    attempts = {'draft': 0, 'terminal': 0}
    write_sessions = {'draft': [], 'terminal': []}

    class FaultSession(Session):
        def execute(self, statement, *args, **kwargs):
            if getattr(statement, 'is_update', False) and statement.table.name == 'messages':
                self.info['draft_write'] = True
            return super().execute(statement, *args, **kwargs)

        def commit(self):
            terminal = any(isinstance(obj, GenerationRun) and obj.status in generation_runs.TERMINAL_GENERATION_STATUSES for obj in self.identity_map.values())
            if not terminal and not self.info.get('draft_write'):
                return super().commit()
            phase = 'terminal' if terminal else 'draft'
            attempts[phase] += 1
            write_sessions[phase].append(self)
            fail = (mode == 'draft' and phase == 'draft' and attempts[phase] == 1) or (
                mode in {'terminal', 'double', 'uncertain', 'nonretryable'} and phase == 'terminal' and attempts[phase] == 1
            ) or mode == 'permanent'
            if fail:
                if mode == 'uncertain':
                    super().commit()
                cause = sqlite3.OperationalError('no such table: private SQL data' if mode == 'nonretryable' else 'database is locked')
                raise OperationalError('PRIVATE SQL', {'secret': 'PRIVATE PARAMS'}, cause)
            return super().commit()

    factory = sessionmaker(bind=engine, class_=FaultSession, expire_on_commit=False, autoflush=False)
    monkeypatch.setattr(worker, 'SessionLocal', factory)
    monkeypatch.setattr(generation_runs, 'SessionLocal', factory)

    class Completions:
        calls = 0

        async def create(self, **kwargs):
            self.calls += 1

            async def chunks():
                yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content='Partial '))], usage=None)
                if mode == 'double':
                    raise RuntimeError('PRIVATE PROVIDER ERROR')
                yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content='complete'))], usage=None)
                yield SimpleNamespace(choices=[], usage=SimpleNamespace(prompt_tokens=10, completion_tokens=2))
            return chunks()

    provider = Completions()
    monkeypatch.setattr(chat_providers, 'client', SimpleNamespace(chat=SimpleNamespace(completions=provider)))
    events = _run_worker(ids)
    authenticated_client.portal.call(drain_observability_writes)
    assert provider.calls == 1
    assert sum(event['type'] in {'done', 'error'} for event in events) == 1
    assert ''.join(event['content'] for event in events if event['type'] == 'delta') == ('Partial ' if mode == 'double' else 'Partial complete')
    with SessionLocal() as db:
        run = db.get(GenerationRun, ids['run_id'])
        message = db.get(Message, ids['assistant_message_id'])
        if mode in {'permanent', 'nonretryable'}:
            assert events[-1]['type'] == 'error'
            assert run.status == GenerationRunStatus.RUNNING
            assert attempts['terminal'] <= 3
        elif mode == 'double':
            assert run.status == GenerationRunStatus.FAILED
            assert message.status == 'error'
            assert message.content == ('Partial ' if mode == 'double' else 'Partial complete')
        else:
            assert events[-1]['type'] == 'done'
            assert run.status == GenerationRunStatus.COMPLETED
            assert message.content == 'Partial complete'
        assert db.scalar(select(func.count(Message.id)).where(Message.conversation_id == ids['conversation_id'])) == 2
        assert db.scalar(select(func.count(AIUsageEvent.id)).where(AIUsageEvent.conversation_id == ids['conversation_id'], AIUsageEvent.purpose == 'chat')) == 1
    if mode == 'draft':
        assert attempts['draft'] >= 2
        assert write_sessions['draft'][0] is not write_sessions['draft'][1]
    if mode in {'terminal', 'double'}:
        assert attempts['terminal'] == 2
        assert write_sessions['terminal'][0] is not write_sessions['terminal'][1]
    if mode == 'uncertain':
        assert attempts['terminal'] == 1
    text = '\n'.join(record.getMessage() for record in caplog.records)
    diagnostic_events = [json.loads(record.getMessage()) for record in caplog.records
                         if record.name == 'velorian.observability' and record.getMessage().startswith('{')]
    diagnostic_events = [event for event in diagnostic_events if event.get('run_id') == ids['run_id']]
    if mode == 'draft':
        draft_failures = [event for event in diagnostic_events if event['event'] == 'GENERATION_DRAFT_SAVE_FAILED']
        assert draft_failures[0]['error_stage'] == 'draft'
        assert draft_failures[0]['save_attempt'] == 1
        assert draft_failures[0]['exception_type'] == 'OperationalError'
        assert draft_failures[0]['partial_chars'] == len('Partial ')
        assert draft_failures[0]['sequence'] == 0
    if mode == 'double':
        provider = [event for event in diagnostic_events if event['event'] == 'AI_PROVIDER_ATTEMPT_FINISHED']
        primary = [event for event in diagnostic_events if event['event'] == 'AI_REQUEST_FAILED']
        finalization = [event for event in diagnostic_events if event['event'] == 'GENERATION_FINALIZATION_FAILED']
        assert len(provider) == 1 and primary and finalization
        assert provider[0]['status'] == 'error'
        assert provider[0]['finish_reason'] == 'unknown'
        assert provider[0]['exception_type'] == 'RuntimeError'
        assert primary[0]['error_stage'] == 'provider_stream'
        assert primary[0]['exception_type'] == 'RuntimeError'
        assert primary[0]['partial_chars'] == len('Partial ')
        assert primary[0]['timestamp'] <= finalization[0]['timestamp']
        assert finalization[0]['error_stage'] == 'finalization'
        assert finalization[0]['save_attempt'] == 1
        assert finalization[0]['sequence'] == 1
        assert finalization[0].get('db_driver_code') is None
    if mode == 'uncertain':
        write_errors = [event for event in diagnostic_events if event['event'] == 'GENERATION_FINALIZATION_WRITE_ERROR']
        assert len(write_errors) == 1
        assert write_errors[0]['save_attempt'] == 1
        assert write_errors[0]['result'] == 'transaction_outcome_unconfirmed'
        assert any(event['event'] == 'GENERATION_FINALIZATION_RECOVERED' for event in diagnostic_events)
    if mode == 'permanent':
        provider_attempt, = [event for event in diagnostic_events if event['event'] == 'AI_PROVIDER_ATTEMPT_FINISHED']
        assert provider_attempt['status'] == 'success'
        exhausted, = [event for event in diagnostic_events if event['event'] == 'GENERATION_PERSISTENCE_EXHAUSTED']
        assert exhausted['error_stage'] == 'persistence_exhausted'
        assert exhausted['exception_type'] == 'OperationalError'
        assert exhausted['provider'] == 'groq'
    assert 'PRIVATE SQL' not in text and 'PRIVATE PARAMS' not in text
    assert 'PRIVATE PROVIDER ERROR' not in text
    if mode == 'nonretryable':
        assert attempts['terminal'] == 1


def test_late_draft_cannot_overwrite_stopped_run(authenticated_client):
    ids = _seed_generation(authenticated_client)
    generation_runs.start_generation_run(user_id=ids['user_id'], run_id=ids['run_id'])
    generation_runs.finalize_generation_run(user_id=ids['user_id'], run_id=ids['run_id'],
        status=GenerationRunStatus.STOPPED, assistant_content='Longer stopped text')
    worker._persist_generation_message(ids['assistant_message_id'], content='old', status='streaming')
    with SessionLocal() as db:
        message = db.get(Message, ids['assistant_message_id'])
        assert message.status == 'cancelled'
        assert message.content == 'Longer stopped text'


def test_shorter_draft_does_not_regress_persisted_content(authenticated_client):
    ids = _seed_generation(authenticated_client)
    worker._persist_generation_message(ids['assistant_message_id'], content='Latest draft', status='streaming')
    worker._persist_generation_message(ids['assistant_message_id'], content='Old', status='streaming')
    with SessionLocal() as db:
        assert db.get(Message, ids['assistant_message_id']).content == 'Latest draft'


@pytest.mark.parametrize('code,retry', [('40001',True), ('40P01',True), ('55P03',True), ('42P01',False), ('23505',False)])
def test_postgres_retries_only_recognized_transaction_errors(code, retry):
    class DatabaseError(Exception):
        sqlstate = code
    assert worker._transient_generation_write_error(OperationalError('sql', {}, DatabaseError())) is retry


def test_retry_backoff_is_cancellable_and_deadline_bounded(monkeypatch):
    async def scenario():
        waiting = asyncio.Event()
        calls = 0
        async def operation():
            nonlocal calls
            calls += 1
            raise OperationalError('sql', {}, sqlite3.OperationalError('database is locked'))
        async def pause(delay):
            waiting.set()
            await asyncio.Event().wait()
        monkeypatch.setattr(worker.asyncio, 'sleep', pause)
        task = asyncio.create_task(worker._retry_generation_write(operation, deadline=worker.time.monotonic()+10))
        await waiting.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert calls == 1
        with pytest.raises(OperationalError):
            await worker._retry_generation_write(operation, deadline=worker.time.monotonic()-1)
        assert calls == 2
    asyncio.run(scenario())


def test_stop_wins_during_finalization_retry(authenticated_client, monkeypatch):
    ids = _seed_generation(authenticated_client)
    generation_runs.start_generation_run(user_id=ids['user_id'], run_id=ids['run_id'])
    original = worker.finalize_generation_run
    attempts = 0
    def fail_once(**kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OperationalError('sql', {}, sqlite3.OperationalError('database is locked'))
        return original(**kwargs)
    async def stop_during_pause(_delay):
        generation_runs.finalize_generation_run(user_id=ids['user_id'], run_id=ids['run_id'],
            status=GenerationRunStatus.STOPPED, assistant_content='Stopped partial')
    monkeypatch.setattr(worker, 'finalize_generation_run', fail_once)
    monkeypatch.setattr(worker.asyncio, 'sleep', stop_during_pause)
    run, changed = asyncio.run(worker._finalize_generation_with_retries(user_id=ids['user_id'],
        run_id=ids['run_id'], status=GenerationRunStatus.COMPLETED, assistant_content='Late completion'))
    assert run.status == GenerationRunStatus.STOPPED and not changed
    with SessionLocal() as db:
        assert db.get(Message, ids['assistant_message_id']).content == 'Stopped partial'


def test_uncertain_generated_file_commit_keeps_referenced_object(authenticated_client, monkeypatch):
    ids = _seed_generation(authenticated_client)
    original = worker.finalize_generation_run
    commits = 0
    def uncertain_commit(**kwargs):
        nonlocal commits
        result = original(**kwargs)
        commits += 1
        if commits == 1:
            raise OperationalError('private sql', {}, sqlite3.OperationalError('database is locked'))
        return result
    async def stream(*_args, **_kwargs):
        yield 'File result\n```file:result.txt\nSaved content\n```'
    monkeypatch.setattr(worker, 'finalize_generation_run', uncertain_commit)
    monkeypatch.setattr(worker, '_stream_ai_deltas', stream)
    events = []
    asyncio.run(worker._execute_chat_generation(replace(_spec(ids), prompt='Create file result.txt'),
        lambda event: events.append(json.loads(event)), lambda: GenerationRunStatus.INTERRUPTED))
    assert events[-1]['type'] == 'done'
    assert commits == 1
    with SessionLocal() as db:
        attachments = list(db.scalars(select(Attachment).where(Attachment.message_id == ids['assistant_message_id'])))
        assert len(attachments) == 1
    response = authenticated_client.get(events[-1]['message']['attachments'][0]['downloadUrl'])
    assert response.status_code == 200
    assert response.content == b'Saved content'
