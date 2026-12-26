from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True, slots=True)
class ContentArtifact:
    """Future user-provided / licensed content artifact interface.

    Stage 6 MVP does not fetch or process transcripts, video, audio, frames or
    scenes itself. Only explicit user-supplied or licensed artifacts may be
    registered through this interface in a future iteration.
    """

    artifact_id: str
    video_id: str
    artifact_type: str  # transcript | document | licensed_audio | licensed_visual
    source_license: str
    provided_at: datetime
    metadata: dict[str, object] = field(default_factory=dict)


class ContentIntelligenceProvider(ABC):
    """Interface only: no scraping, no unauthorized transcript fetching."""

    @abstractmethod
    def list_artifacts(self, video_id: str) -> list[ContentArtifact]:
        raise NotImplementedError

    def limitations(self) -> list[str]:
        return [
            "Content Intelligence is an interface-only placeholder in the Stage 6 MVP.",
            "No audio/video/frame/scene analysis or unauthorized transcript collection "
            "is implemented.",
        ]


class EmptyContentIntelligenceProvider(ContentIntelligenceProvider):
    """Default MVP implementation: no content artifacts are available."""

    def list_artifacts(self, video_id: str) -> list[ContentArtifact]:
        return []
