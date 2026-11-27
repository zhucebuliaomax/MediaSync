from __future__ import annotations

import hashlib
import inspect
import re
import sys
import types
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mediasync import db
from mediasync.errors import error_summary
from mediasync.config import settings
from mediasync.synccore.plugin_api import PLUGIN_API_VERSION, PluginContext


CORE_SETTING_KEYS = ("tmdb_api_token",)


@dataclass(frozen=True)
class LoadedPlugin:
    path: Path
    fingerprint: str
    module_name: str
    instance: Any


@dataclass(frozen=True)
class PluginProblem:
    filename: str
    message: str


_cache: dict[Path, LoadedPlugin] = {}
_registry: tuple[list[Any], list[PluginProblem]] | None = None


def _fingerprint(directory: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(directory.rglob("*.py")):
        digest.update(str(path.relative_to(directory)).encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _load(path: Path, fingerprint: str) -> LoadedPlugin:
    module_name = f"mediasync_runtime_plugin_{path.stem}_{fingerprint[:12]}"
    module = types.ModuleType(module_name)
    module.__file__ = str(path)
    sys.modules[module_name] = module
    try:
        source = path.read_text(encoding="utf-8")
        exec(compile(source, str(path), "exec"), module.__dict__)
        instance = getattr(module, "plugin", None)
        if instance is None:
            factory = getattr(module, "create_plugin", None)
            instance = factory() if callable(factory) else None
        if instance is None or not hasattr(instance, "manifest") or not callable(
            getattr(instance, "mark", None)
        ):
            raise RuntimeError("必须导出 plugin 实例或 create_plugin()，并实现 manifest/mark")
        manifest = instance.manifest
        if manifest.plugin_api_version != PLUGIN_API_VERSION:
            raise RuntimeError(
                f"plugin API {manifest.plugin_api_version} 不兼容，核心要求 {PLUGIN_API_VERSION}"
            )
        if not re.fullmatch(r"[A-Za-z0-9_]+", manifest.plugin_id):
            raise RuntimeError("plugin_id 只能包含字母、数字和下划线")
        if manifest.plugin_id != path.parent.name:
            raise RuntimeError(
                f"plugin_id 必须与目录名一致：{manifest.plugin_id} != {path.parent.name}"
            )
        if not inspect.iscoroutinefunction(instance.mark):
            raise RuntimeError("mark 必须是 async 方法")
        return LoadedPlugin(path, fingerprint, module_name, instance)
    except Exception:
        sys.modules.pop(module_name, None)
        raise


def initialize_plugins() -> tuple[list[Any], list[PluginProblem]]:
    """Load the plugin registry once for the lifetime of this process."""
    global _registry
    if _registry is not None:
        return _registry
    directory = Path(settings.plugin_dir)
    if not directory.exists():
        _registry = ([], [PluginProblem(str(directory), "插件目录不存在")])
        return _registry

    found: list[Any] = []
    problems: list[PluginProblem] = []
    seen_ids: set[str] = set()
    active_paths: set[Path] = set()
    for plugin_directory in sorted(item for item in directory.iterdir() if item.is_dir()):
        if plugin_directory.name.startswith("_"):
            continue
        path = plugin_directory / "plugin.py"
        if not path.is_file():
            problems.append(PluginProblem(plugin_directory.name, "缺少入口文件 plugin.py"))
            continue
        active_paths.add(path)
        try:
            fingerprint = _fingerprint(plugin_directory)
            loaded = _cache.get(path)
            if loaded is None or loaded.fingerprint != fingerprint:
                previous = loaded
                loaded = _load(path, fingerprint)
                _cache[path] = loaded
                if previous:
                    sys.modules.pop(previous.module_name, None)
            plugin_id = loaded.instance.manifest.plugin_id
            if plugin_id in seen_ids:
                raise RuntimeError(f"重复的 plugin_id: {plugin_id}")
            seen_ids.add(plugin_id)
            found.append(loaded.instance)
        except Exception as exc:
            previous = _cache.pop(path, None)
            if previous:
                sys.modules.pop(previous.module_name, None)
            problems.append(
                PluginProblem(plugin_directory.name, error_summary(exc, f"插件加载失败（{type(exc).__name__}）"))
            )
    for stale in set(_cache) - active_paths:
        previous = _cache.pop(stale, None)
        if previous:
            sys.modules.pop(previous.module_name, None)
    _registry = (found, problems)
    return _registry


def discover() -> tuple[list[Any], list[PluginProblem]]:
    """Return the startup registry without rescanning plugin files."""
    return initialize_plugins()


def reset_plugin_registry() -> None:
    """Reset process state for tests; production reloads plugins by restarting."""
    global _registry
    for loaded in _cache.values():
        sys.modules.pop(loaded.module_name, None)
    _cache.clear()
    _registry = None


def setting_key(plugin_id: str, key: str) -> str:
    return f"plugin_{plugin_id}_{key}"


def is_enabled(plugin_id: str) -> bool:
    return db.get_setting(setting_key(plugin_id, "enabled")) == "1"


def context_for(plugin: Any, overrides: dict[str, str] | None = None) -> PluginContext:
    plugin_id = plugin.manifest.plugin_id
    plugin_keys = {
        setting_key(plugin_id, field.key) for field in plugin.manifest.settings
    }
    plugin_keys.update(setting_key(plugin_id, key) for key in plugin.manifest.credential_keys)
    stored = db.get_settings([*plugin_keys, *CORE_SETTING_KEYS])
    values = {}
    for field in plugin.manifest.settings:
        values[field.key] = stored.get(setting_key(plugin_id, field.key), "")
    for key in plugin.manifest.credential_keys:
        value = values.get(key) or stored.get(setting_key(plugin_id, key), "")
        values[key] = value
    core_values = {key: stored.get(key, "") for key in CORE_SETTING_KEYS}
    core_values["admin_public_url"] = getattr(settings, "admin_public_url", "")
    context = PluginContext(plugin_id, values, core_values)
    value_provider = getattr(plugin, "settings_values", None)
    if callable(value_provider):
        provided = value_provider(context)
        if provided:
            values.update({str(key): str(value) for key, value in provided.items()})
    if overrides:
        values.update(overrides)
    return PluginContext(plugin_id, values, core_values)


def get_plugin(plugin_id: str) -> Any | None:
    return next(
        (item for item in discover()[0] if item.manifest.plugin_id == plugin_id), None
    )
