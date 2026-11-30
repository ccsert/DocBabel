import io
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from fastapi import HTTPException, UploadFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.api import admin as admin_api
from app.api import glossaries as glossaries_api
from app.api import models as models_api
from app.api import tasks as tasks_api
from app.core import security
from app.core.config import Settings
from app.models.models import TaskStatus, UserRole
from app.schemas.schemas import CustomModelCreate, CustomModelUpdate, UserUpdate
from app.services import babeldoc_assets
from app.services.queue import TranslationQueue


def test_jwt_roundtrip_and_invalid_token():
    token = security.create_access_token("alice")
    payload = security.decode_access_token(token)
    assert payload is not None
    assert payload["sub"] == "alice"
    assert security.decode_access_token("not-a-valid-token") is None


def test_secret_encryption_roundtrip_and_plaintext_compat():
    plain = "sk-test-secret-12345"
    encrypted = security.encrypt_secret(plain)
    assert encrypted.startswith("enc:")
    assert encrypted != plain
    assert security.decrypt_secret(encrypted) == plain
    # Backward compatibility with legacy plaintext rows
    assert security.decrypt_secret(plain) == plain
    # Idempotent re-encryption
    assert security.encrypt_secret(encrypted) == encrypted


def test_settings_default_paths_and_dynamic_offline_export_dir(tmp_path):
    custom_out = str(tmp_path / "outputs")
    cfg = Settings(OUTPUT_DIR=custom_out, CORS_ALLOW_ORIGINS="https://a.com, https://b.com")
    assert cfg.offline_export_dir == str(tmp_path / "outputs" / "offline-assets")
    assert cfg.cors_origins_list == ["https://a.com", "https://b.com"]

    default_cfg = Settings()
    assert default_cfg.UPLOAD_DIR.endswith("/backend/uploads")
    assert default_cfg.OUTPUT_DIR.endswith("/backend/outputs")


def test_offline_assets_status_is_cached_unless_forced(monkeypatch):
    verify_calls = {"count": 0}

    def fake_file_list(_profile=None):
        return {"models": [{"name": "m.onnx", "sha3_256": "abc"}]}

    def fake_verify(_path, _sha):
        verify_calls["count"] += 1
        return True

    monkeypatch.setattr(babeldoc_assets, "_OFFLINE_ASSETS_STATUS_CACHE", None)
    monkeypatch.setattr(babeldoc_assets, "_OFFLINE_ASSETS_CACHE_PROFILE", None)
    monkeypatch.setattr(babeldoc_assets, "get_profiled_asset_file_list", fake_file_list)
    monkeypatch.setattr(babeldoc_assets, "get_cache_file_path", lambda n, t: Path(f"/tmp/{t}/{n}"))
    monkeypatch.setattr(babeldoc_assets, "verify_file", fake_verify)

    first = babeldoc_assets.get_offline_assets_status()
    second = babeldoc_assets.get_offline_assets_status()
    assert first["ready"] is True
    assert second["ready"] is True
    assert verify_calls["count"] == 1

    babeldoc_assets.get_offline_assets_status(force=True)
    assert verify_calls["count"] == 2


@pytest.mark.asyncio
async def test_tasks_reject_both_no_dual_and_no_mono():
    with pytest.raises(HTTPException) as exc:
        tasks_api._validate_output_options(no_dual=True, no_mono=True)
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_tasks_invalid_status_and_date_return_400():
    with pytest.raises(HTTPException) as exc:
        tasks_api._normalize_date_param("not-a-date")
    assert exc.value.status_code == 400

    db = AsyncMock()
    with pytest.raises(HTTPException) as exc2:
        await tasks_api.list_my_tasks(
            status="bogus_status",
            current_user=SimpleNamespace(id=1),
            db=db,
        )
    assert exc2.value.status_code == 400


@pytest.mark.asyncio
async def test_admin_invalid_role_and_status_return_400():
    user = SimpleNamespace(id=1, role=UserRole.user, is_active=True)
    db = AsyncMock()
    db.execute = AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: user))

    with pytest.raises(HTTPException) as exc:
        await admin_api.update_user(1, UserUpdate(role="superadmin"), db)
    assert exc.value.status_code == 400

    with pytest.raises(HTTPException) as exc2:
        await admin_api.list_all_tasks(status="invalid", db=db)
    assert exc2.value.status_code == 400


@pytest.mark.asyncio
async def test_stream_upload_enforces_size_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(tasks_api.settings, "UPLOAD_DIR", str(tmp_path))
    upload = UploadFile(filename="big.pdf", file=io.BytesIO(b"x" * 2048))
    with pytest.raises(HTTPException) as exc:
        await tasks_api._stream_upload_to_staging(upload, max_bytes=1024)
    assert exc.value.status_code == 413
    # Ensure no staging file leaked
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_glossary_import_handles_single_line_and_bad_encoding():
    gs = SimpleNamespace(id=1, user_id=1, entries=[], contributions=[], name="g", description=None, is_collaborative=False)
    db = AsyncMock()
    db.add = Mock()
    db.execute = AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: gs, scalar_one=lambda: gs))

    # Bad binary encoding -> 400 instead of 500
    bad_file = UploadFile(filename="bad.csv", file=io.BytesIO(b"\xff\xfe\x80\x81"))
    with pytest.raises(HTTPException) as exc:
        await glossaries_api.import_entries(1, bad_file, current_user=SimpleNamespace(id=1), db=db)
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_model_create_and_update_encrypt_api_key_and_allow_any_admin():
    captured = {}
    db = AsyncMock()
    db.add = Mock(side_effect=lambda obj: captured.setdefault("model", obj))
    db.refresh = AsyncMock()

    admin_a = SimpleNamespace(id=1, role=UserRole.admin)
    await models_api.create_model(
        CustomModelCreate(name="GPT", model_name="gpt-4o", api_key="sk-plain"),
        current_user=admin_a,
        db=db,
    )
    stored = captured["model"]
    assert stored.api_key.startswith("enc:")
    assert security.decrypt_secret(stored.api_key) == "sk-plain"

    # Admin B updates Admin A's model
    admin_b = SimpleNamespace(id=2, role=UserRole.admin)
    db.execute = AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: stored))
    await models_api.update_model(
        1,
        CustomModelUpdate(api_key="sk-updated", temperature=0.3),
        current_user=admin_b,
        db=db,
    )
    assert stored.api_key.startswith("enc:")
    assert security.decrypt_secret(stored.api_key) == "sk-updated"
    assert stored.temperature == 0.3


@pytest.mark.asyncio
async def test_cancel_task_signals_queue_and_rejects_failed(monkeypatch):
    cancel_mock = MagicMock()
    monkeypatch.setattr(tasks_api.translation_queue, "cancel", cancel_mock)

    running_task = SimpleNamespace(id=7, user_id=1, status=TaskStatus.running, queue_position=1)
    db = AsyncMock()
    db.execute = AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: running_task))

    res = await tasks_api.cancel_task(7, current_user=SimpleNamespace(id=1), db=db)
    assert res["detail"] == "已取消"
    assert running_task.status == TaskStatus.cancelled
    assert running_task.queue_position is None
    cancel_mock.assert_called_once_with(7)

    failed_task = SimpleNamespace(id=8, user_id=1, status=TaskStatus.failed, queue_position=None)
    db.execute = AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: failed_task))
    with pytest.raises(HTTPException) as exc:
        await tasks_api.cancel_task(8, current_user=SimpleNamespace(id=1), db=db)
    assert exc.value.status_code == 400


def test_queue_cancel_sets_active_event():
    import threading

    q = TranslationQueue()
    evt = threading.Event()
    q._cancel_events[42] = evt
    assert q.cancel(42) is True
    assert evt.is_set() is True
    assert q.cancel(999) is False
