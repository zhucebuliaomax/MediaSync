import re
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from mediasync import admin_app, db
from mediasync.synccore import plugin_loader


def test_dashboard_discovers_builtin_plugins(tmp_path, monkeypatch):
    monkeypatch.setattr(
        db, "settings", SimpleNamespace(database_path=str(tmp_path / "mediasync.db"))
    )
    repository_plugins = Path(__file__).resolve().parents[1] / "plugins"
    monkeypatch.setattr(
        plugin_loader, "settings", SimpleNamespace(plugin_dir=str(repository_plugins))
    )
    plugin_loader._cache.clear()
    monkeypatch.setattr(
        admin_app, "settings", SimpleNamespace(admin_password="dev", log_limit=10)
    )

    with TestClient(admin_app.app) as client:
        login = client.get("/login")
        csrf = re.search(r'name="csrf" value="([^"]+)"', login.text).group(1)
        response = client.post(
            "/login",
            data={"password": "dev", "csrf": csrf},
            follow_redirects=True,
        )

    assert response.status_code == 200
    assert "NeoDB 插件" in response.text
    assert "TMDB 插件" in response.text
    assert 'action="/plugins/neodb/enabled"' in response.text
    assert "断开" in response.text
    assert 'id="toast-root"' in response.text
    assert 'id="page-error"' not in response.text


def test_plugin_switch_only_changes_dispatch_state(tmp_path, monkeypatch):
    monkeypatch.setattr(
        db, "settings", SimpleNamespace(database_path=str(tmp_path / "mediasync.db"))
    )
    repository_plugins = Path(__file__).resolve().parents[1] / "plugins"
    monkeypatch.setattr(
        plugin_loader, "settings", SimpleNamespace(plugin_dir=str(repository_plugins))
    )
    plugin_loader._cache.clear()
    monkeypatch.setattr(
        admin_app,
        "settings",
        SimpleNamespace(admin_password="dev", log_limit=10, admin_public_url=""),
    )

    with TestClient(admin_app.app) as client:
        login = client.get("/login")
        csrf = re.search(r'name="csrf" value="([^"]+)"', login.text).group(1)
        client.post("/login", data={"password": "dev", "csrf": csrf})
        db.set_setting(plugin_loader.setting_key("tmdb", "session_id"), "keep-me")

        enabled = client.post(
            "/plugins/tmdb/enabled",
            data={"csrf": csrf, "enabled": "1"},
            follow_redirects=True,
        )
        disabled = client.post(
            "/plugins/tmdb/enabled",
            data={"csrf": csrf},
            follow_redirects=True,
        )

    assert "TMDB 已启用" in enabled.text
    assert "TMDB 已断开" in disabled.text
    assert not plugin_loader.is_enabled("tmdb")
    assert db.get_setting(plugin_loader.setting_key("tmdb", "session_id")) == "keep-me"


def test_account_disconnect_clears_credentials_and_disables_plugin(tmp_path, monkeypatch):
    monkeypatch.setattr(
        db, "settings", SimpleNamespace(database_path=str(tmp_path / "mediasync.db"))
    )
    repository_plugins = Path(__file__).resolve().parents[1] / "plugins"
    monkeypatch.setattr(
        plugin_loader, "settings", SimpleNamespace(plugin_dir=str(repository_plugins))
    )
    plugin_loader._cache.clear()
    monkeypatch.setattr(
        admin_app,
        "settings",
        SimpleNamespace(admin_password="dev", log_limit=10, admin_public_url=""),
    )

    with TestClient(admin_app.app) as client:
        login = client.get("/login")
        csrf = re.search(r'name="csrf" value="([^"]+)"', login.text).group(1)
        client.post("/login", data={"password": "dev", "csrf": csrf})
        db.set_setting(plugin_loader.setting_key("tmdb", "session_id"), "remove-me")
        db.set_setting(plugin_loader.setting_key("tmdb", "enabled"), "1")

        response = client.post(
            "/plugins/tmdb/disconnect",
            data={"csrf": csrf},
            follow_redirects=True,
        )

    assert response.status_code == 200
    assert "已断开 TMDB 账号连接" in response.text
    assert not plugin_loader.is_enabled("tmdb")
    assert db.get_setting(plugin_loader.setting_key("tmdb", "session_id")) is None
