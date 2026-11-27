import re
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from mediasync import admin_app, db
from mediasync.inbound.registry import setting_key as inbound_setting_key
from mediasync.synccore import plugin_loader


def test_delivery_view_uses_normalized_media_and_three_state_plugin_results():
    delivery = {
        "id": 7,
        "request_body": '{"Metadata":{"type":"episode","grandparentTitle":"末日地堡","parentTitle":"第一季","title":"第二集"}}',
        "media_type": "episode",
        "media_title": "末日地堡第一季第二集",
        "result": '{"plugins":[{"service":"demo","name":"Demo","status":"ignored","content":"无需处理"}]}',
        "status": "success",
    }
    plugin = SimpleNamespace(
        manifest=SimpleNamespace(plugin_id="demo", name="Demo 插件")
    )

    view = admin_app._delivery_view(delivery, [plugin])

    assert view["media_title"] == "末日地堡第一季第二集"
    assert view["event_status_label"] == "成功"
    assert view["plugins"][0]["status"] == "ignored"
    assert view["plugins"][0]["status_label"] == "忽略"


def test_log_list_and_detail_render_normalized_statuses(tmp_path, monkeypatch):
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
    payload = (
        '{"event":"media.rate","Account":{"title":"max"},"Metadata":'
        '{"type":"season","parentTitle":"末日地堡","title":"第一季"}}'
    )

    with TestClient(admin_app.app) as client:
        login = client.get("/login")
        csrf = re.search(r'name="csrf" value="([^"]+)"', login.text).group(1)
        client.post("/login", data={"password": "dev", "csrf": csrf})
        delivery_id, _ = db.begin_delivery(
            {
                "event_key": "log-view",
                "source": "plex",
                "event_type": "rating.changed",
                "media_title": "末日地堡第一季",
                "media_type": "season",
                "media_ids": [],
                "source_user": "max",
                "request_body": payload,
            }
        )
        db.finish_delivery(
            delivery_id,
            "success",
            '{"plugins":[{"service":"neodb","status":"ignored","content":"不支持"}]}',
        )
        listing = client.get("/logs")
        detail = client.get(f"/logs/{delivery_id}?from=logs")

    assert "事件状态" in listing.text
    assert "插件状态" in listing.text
    assert "编号</th>" not in listing.text
    assert "末日地堡第一季" in listing.text
    assert 'class="dot plugin-result ignored"' in listing.text
    assert f"Webhook #{delivery_id} 末日地堡第一季" in detail.text
    assert "NeoDB：忽略" in detail.text
    assert "<details class=\"request-details\">" in detail.text
    assert "<details class=\"request-details\" open>" not in detail.text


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
    db.init_db()
    db.set_setting(plugin_loader.setting_key("douban", "cookie"), "cookie")
    db.set_setting(plugin_loader.setting_key("douban", "api_key"), "api-key")

    with TestClient(admin_app.app) as client:
        login = client.get("/login")
        csrf = re.search(r'name="csrf" value="([^"]+)"', login.text).group(1)
        response = client.post(
            "/login",
            data={"password": "dev", "csrf": csrf},
            follow_redirects=True,
        )

    assert response.status_code == 200
    assert "NeoDB 插件" not in response.text
    assert "TMDB 插件" not in response.text
    assert ">NeoDB</h2>" in response.text
    assert ">TMDB</h2>" in response.text
    assert 'action="/plugins/yamtrack/settings"' in response.text
    assert "事件来源" in response.text
    assert "标注插件" in response.text
    assert 'action="/inbound-adapters/plex/settings"' in response.text
    assert 'name="account_id"' in response.text
    assert "更换用户" in response.text
    assert 'action="/plugins/neodb/enabled"' in response.text
    assert 'action="/plugins/douban/check"' in response.text
    assert response.text.index('action="/plugins/douban/check"') < response.text.index(
        'action="/plugins/douban/disconnect"'
    )
    assert re.search(
        r'class="plugin-card is-disabled".*?<h2>豆瓣</h2>', response.text, re.DOTALL
    )
    assert "事件源适配器负责验证和筛选上游请求" not in response.text
    assert "验证与保存只检查模块是否可用" not in response.text
    assert "断开" in response.text
    assert 'id="toast-root"' in response.text
    assert 'id="page-error"' not in response.text


def test_yamtrack_does_not_send_saved_password_to_new_instance(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "settings", SimpleNamespace(database_path=str(tmp_path / "db")))
    plugin_dir = Path(__file__).resolve().parents[1] / "plugins"
    monkeypatch.setattr(plugin_loader, "settings", SimpleNamespace(plugin_dir=str(plugin_dir)))
    monkeypatch.setattr(admin_app, "settings", SimpleNamespace(admin_password="dev", log_limit=10))
    with TestClient(admin_app.app) as client:
        csrf = re.search(r'name="csrf" value="([^"]+)"', client.get("/login").text).group(1)
        client.post("/login", data={"password": "dev", "csrf": csrf})
        for key, value in {"base_url": "https://old.example", "username": "max", "password": "secret"}.items():
            db.set_setting(plugin_loader.setting_key("yamtrack", key), value)
        response = client.post("/plugins/yamtrack/settings", follow_redirects=False, data={
            "csrf": csrf, "base_url": "https://new.example", "username": "max", "password": "",
        })
    assert "error=" in response.headers["location"]
    assert "edit=yamtrack" in response.headers["location"]
    assert db.get_setting(plugin_loader.setting_key("yamtrack", "base_url")) == "https://old.example"


def test_plex_account_id_setting_uses_generic_inbound_adapter_form(
    tmp_path, monkeypatch
):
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
        client.post("/login", data={"password": "dev", "csrf": csrf})
        response = client.post(
            "/inbound-adapters/plex/settings",
            data={"csrf": csrf, "account_id": " 12345678 "},
            follow_redirects=True,
        )

    assert response.status_code == 200
    assert "Plex 设置已保存" in response.text
    assert 'class="credential-editor adapter-settings is-configured"' in response.text
    assert db.get_setting(inbound_setting_key("plex", "account_id")) == "12345678"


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
