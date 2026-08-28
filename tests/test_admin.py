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
