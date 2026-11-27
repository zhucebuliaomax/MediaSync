from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Protocol

from mediasync.models import AnnotationRequest, MarkerResult


PLUGIN_API_VERSION = "2"


@dataclass(frozen=True)
class SettingField:
    key: str
    label: str
    secret: bool = False
    required: bool = False
    placeholder: str = ""
    help_text: str = ""
    persist: bool = True
    bound_to: tuple[str, ...] = ()


@dataclass(frozen=True)
class PluginManifest:
    plugin_api_version: str
    plugin_id: str
    name: str
    description: str
    capabilities: frozenset[str]
    settings: tuple[SettingField, ...] = ()
    credential_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class PluginContext:
    plugin_id: str
    values: Mapping[str, str]
    core_values: Mapping[str, str]

    def get(self, key: str, default: str = "") -> str:
        return self.values.get(key, default)

    def get_core(self, key: str, default: str = "") -> str:
        return self.core_values.get(key, default)


class AnnotationPlugin(Protocol):
    manifest: PluginManifest

    async def mark(
        self, request: AnnotationRequest, context: PluginContext
    ) -> MarkerResult: ...
