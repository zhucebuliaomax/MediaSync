from __future__ import annotations

from typing import Any

from mediasync import db
from mediasync.inbound.plex import adapter as plex_adapter


_ADAPTERS = (plex_adapter,)


def adapters() -> tuple[Any, ...]:
    return _ADAPTERS


def get_adapter(adapter_id: str) -> Any | None:
    return next(
        (item for item in _ADAPTERS if item.manifest.adapter_id == adapter_id), None
    )


def setting_key(adapter_id: str, key: str) -> str:
    return f"inbound_adapter_{adapter_id}_{key}"


def values_for(adapter: Any) -> dict[str, str]:
    adapter_id = adapter.manifest.adapter_id
    setting_keys = [setting_key(adapter_id, field.key) for field in adapter.manifest.settings]
    stored = db.get_settings(setting_keys)
    return {
        field.key: stored.get(setting_key(adapter_id, field.key), "")
        for field in adapter.manifest.settings
    }
