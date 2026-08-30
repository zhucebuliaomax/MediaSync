from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Protocol

from mediasync.models import MediaEvent


@dataclass(frozen=True)
class InboundSettingField:
    key: str
    label: str
    required: bool = False
    secret: bool = False
    placeholder: str = ""
    help_text: str = ""


@dataclass(frozen=True)
class InboundAdapterManifest:
    adapter_id: str
    name: str
    description: str
    settings: tuple[InboundSettingField, ...] = ()


@dataclass(frozen=True)
class InboundResult:
    event: MediaEvent | None
    message: str = ""


class InboundAdapter(Protocol):
    manifest: InboundAdapterManifest

    def receive(
        self, payload_text: str, values: Mapping[str, str]
    ) -> InboundResult: ...
