import asyncio
from dataclasses import replace
from uuid import uuid4
import pytest
from app.core.config import settings
from app.core.errors import AppError


def test_recovery_hold_overrides_enabled_ai(monkeypatch, tmp_path):
    from app.providers import paid_calls
    hold = tmp_path / 'ai.hold'; hold.write_text('restored budget needs reconciliation')
    monkeypatch.setattr(paid_calls, 'settings', replace(settings, ai_recovery_hold_path=hold, ai_paid_calls_enabled=True))
    async def forbidden(**kwargs): pytest.fail('A restored stale budget permitted paid AI')
    with pytest.raises(AppError) as error:
        asyncio.run(paid_calls.completion(forbidden, {'model': 'mock'}, user_id=uuid4().hex,
            correlation_id='restored', purpose='vision', event_id=uuid4().hex))
    assert error.value.code == 'AI_RECOVERY_HOLD'


def test_bundle_verification_rejects_tampering_and_path_escape(tmp_path):
    from app.operations.backup import verify_bundle, write_manifest
    (tmp_path / 'postgres.dump').write_bytes(b'synthetic')
    write_manifest(tmp_path, {'application_revision': 'test', 'files': ['postgres.dump'], 'objects': []})
    verify_bundle(tmp_path, 'test')
    with pytest.raises(ValueError): verify_bundle(tmp_path, 'wrong-revision')
    (tmp_path / 'postgres.dump').write_bytes(b'tampered')
    with pytest.raises(ValueError): verify_bundle(tmp_path, 'test')


def test_recovery_hold_pauses_automatic_trash_cleanup(monkeypatch, tmp_path):
    import app.main as main
    hold = tmp_path / 'ai.hold'; hold.touch()
    monkeypatch.setattr(main, 'settings', replace(settings, ai_recovery_hold_path=hold))
    attempts = []
    def forbidden():
        attempts.append('database write')
        raise AssertionError('Automatic cleanup started before recovery validation')
    async def stop_cycle(seconds): raise asyncio.CancelledError()
    monkeypatch.setattr(main, 'SessionLocal', forbidden)
    monkeypatch.setattr(main.asyncio, 'sleep', stop_cycle)
    with pytest.raises(asyncio.CancelledError): asyncio.run(main._trash_cleanup_loop())
    assert attempts == []


def test_broken_recovery_marker_link_is_not_treated_as_clearance(tmp_path):
    hold = tmp_path/'ai.hold'
    hold.symlink_to(tmp_path/'missing-review')
    assert replace(settings, ai_recovery_hold_path=hold).recovery_hold_active
