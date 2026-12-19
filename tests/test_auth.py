"""Account switching, fresh disease discovery and import preconditions."""
import asyncio
from unittest.mock import Mock, patch

import pytest
from fastapi import HTTPException

from app import main
from app.adapters import AdapterError, BusinessAdapter
from app.config import Settings


@pytest.fixture
def session(monkeypatch, tmp_path):
    settings = Settings(root_path=str(tmp_path), auth_username="user-a", auth_password="password-a")
    adapter = BusinessAdapter(settings)
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "business", adapter)
    monkeypatch.setattr(main.repo, "save_settings", Mock())
    monkeypatch.setattr(main.repo, "save_event", Mock())
    return settings, adapter


def test_relogin_always_fetches_all_current_diseases(session):
    settings, adapter = session
    adapter._projects = [{"name": "Old"}]
    def login():
        settings.auth_token = "new-token"
        adapter.authenticated = True
    adapter._login = Mock(side_effect=login)
    adapter._get_json = Mock(side_effect=[
        {"data": [{"name": "First"}]},
        {"data": [{"name": "First"}, {"name": "Added"}]},
    ])
    assert main.test_authentication()["diseases"]["names"] == ["First"]
    result = main.test_authentication()
    assert result["authenticated"] is True
    assert result["username"] == "user-a"
    assert result["diseases"]["count"] == 2
    assert (main.Path(settings.root_path) / "Added").is_dir()
    assert adapter._get_json.call_count == 2
    assert "new-token" not in str(result)


def test_login_failure_drops_previous_session_and_project_cache(session):
    settings, adapter = session
    settings.auth_token, settings.auth_uid = "old-token", "old-uid"
    adapter.authenticated, adapter._projects = True, [{"name": "Old"}]
    adapter._login = Mock(side_effect=AdapterError("auth_failed", "密码错误"))
    with pytest.raises(HTTPException) as error:
        main.login(main.LoginPayload(username="user-b", password="wrong"))
    assert error.value.status_code == 400
    assert settings.auth_username == "user-b"
    assert settings.auth_token == settings.auth_uid == ""
    assert adapter._projects is None
    assert not adapter.authenticated


def test_status_without_credentials_requires_login_without_network(session):
    settings, adapter = session
    settings.auth_password = ""
    adapter.enabled_diseases = Mock()
    result = main.auth_status()
    assert result["authenticated"] is False
    assert result["diseases"]["ok"] is False
    adapter.enabled_diseases.assert_not_called()


def test_sync_failure_is_visible_and_does_not_return_old_libraries(session):
    settings, adapter = session
    adapter._projects = [{"name": "Old"}]
    adapter._get_json = Mock(side_effect=AdapterError("business_api_failed", "连接失败"))
    result = main.auth_status()
    assert result["diseases"] == {"ok": False, "message": "连接失败"}
    assert adapter._projects is None


def test_http_200_auth_failure_invalidates_session(session):
    settings, adapter = session
    settings.auth_token = "expired"
    adapter.authenticated = True
    adapter._get_json = Mock(return_value={"code": 401, "data": None})
    main.auth_status()
    assert not adapter.authenticated
    assert not settings.auth_token


def test_new_login_replaces_old_uid_even_when_response_has_no_uid(session):
    settings, adapter = session
    settings.auth_uid = "old-user"
    key = Mock()
    key.json.return_value = {"data": "public-key"}
    response = Mock()
    response.json.return_value = {"data": {"token": "new-token"}}
    with patch("app.adapters.httpx.get", return_value=key), patch("app.adapters.httpx.post", return_value=response), patch("app.adapters._rsa_encrypt", return_value="encrypted"):
        adapter._login()
    assert settings.auth_uid == ""
    assert adapter.authenticated


def test_worker_does_not_consume_tasks_before_login(session):
    async def stop(_):
        raise asyncio.CancelledError
    with patch.object(main.repo, "connection") as connection, patch.object(main.asyncio, "sleep", side_effect=stop), patch.object(main, "running", True):
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(main.worker_loop())
    connection.assert_not_called()
