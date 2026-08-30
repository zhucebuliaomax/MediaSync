from pathlib import Path
from types import SimpleNamespace

from mediasync.synccore import plugin_loader


PLUGIN_SOURCE = '''
from mediasync.models import MarkerResult
from mediasync.synccore.plugin_api import PLUGIN_API_VERSION, PluginManifest

class Demo:
    manifest = PluginManifest(
        plugin_api_version=PLUGIN_API_VERSION,
        plugin_id="demo",
        name="{name}",
        description="demo",
        capabilities=frozenset({{"complete"}}),
    )
    async def mark(self, request, context):
        return MarkerResult("demo", "success", "ok")

plugin = Demo()
'''


def test_discover_keeps_startup_registry_until_process_reset(tmp_path, monkeypatch):
    plugin_loader.reset_plugin_registry()
    monkeypatch.setattr(plugin_loader, "settings", SimpleNamespace(plugin_dir=str(tmp_path)))
    directory = Path(tmp_path) / "demo"
    directory.mkdir()
    path = directory / "plugin.py"
    path.write_text(PLUGIN_SOURCE.format(name="first"), encoding="utf-8")

    plugins, problems = plugin_loader.discover()
    assert not problems
    assert plugins[0].manifest.name == "first"

    path.write_text(PLUGIN_SOURCE.format(name="second"), encoding="utf-8")
    plugins, problems = plugin_loader.discover()
    assert not problems
    assert plugins[0].manifest.name == "first"

    plugin_loader.reset_plugin_registry()
    plugins, problems = plugin_loader.discover()
    assert not problems
    assert plugins[0].manifest.name == "second"
    plugin_loader.reset_plugin_registry()
