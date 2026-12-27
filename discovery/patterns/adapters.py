"""Optional heavy/GPU vision adapter boundary for Stage 8.2.

No heavy model or external vision API is implemented or called in Stage 8.2.
The adapter is disabled by default and only an explicit placeholder boundary is
provided; deterministic local Pillow extractors remain the safe fallback.
"""
from __future__ import annotations

from typing import Protocol


class VisionAdapterError(RuntimeError):
    """Base error for optional vision adapters."""


class VisionAdapterUnavailable(VisionAdapterError):
    """The configured optional adapter is disabled or not installed."""


class VisionAdapter(Protocol):
    enabled: bool
    name: str

    def extract(self, image: object) -> dict[str, object]:
        ...


class DisabledVisionAdapter:
    """Default adapter: always disabled and never performs network/GPU work."""

    enabled = False
    name = "disabled"

    def extract(self, image: object) -> dict[str, object]:
        raise VisionAdapterUnavailable(
            "heavy/external vision adapter is disabled by default in Stage 8.2"
        )


__all__ = [
    "DisabledVisionAdapter",
    "VisionAdapter",
    "VisionAdapterError",
    "VisionAdapterUnavailable",
]
