"""Optional transcript storage. No network fetch or fabricated transcript text."""
from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from datetime import datetime

from discovery.database.models import Video, VideoTranscript
from discovery.timeutils import to_utc, utc_now


class TranscriptStore:
    def __init__(self, database, *, clock: Callable[[], datetime] = utc_now) -> None:
        self.db = database
        self._clock = clock

    def save_transcript(
        self,
        video_id: str,
        text: str,
        *,
        language: str | None = None,
        source: str = "manual",
        segments: list[Mapping[str, object]] | None = None,
        captured_at: datetime | None = None,
    ) -> dict[str, object]:
        if not isinstance(video_id, str) or not video_id.strip():
            raise ValueError("video_id must be a non-empty string")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("transcript text must not be empty")
        timestamp = to_utc(captured_at) if captured_at is not None else to_utc(self._clock())
        language_value = str(language).strip().lower()[:16] if language else None
        source_value = str(source or "manual").strip()[:32] or "manual"
        with self.db.session() as session:
            if session.get(Video, video_id) is None:
                raise LookupError(f"Video {video_id} does not exist")
            from sqlalchemy import select

            existing = session.scalars(
                select(VideoTranscript).where(
                    VideoTranscript.video_id == video_id,
                    VideoTranscript.language == language_value,
                    VideoTranscript.source == source_value,
                    VideoTranscript.captured_at == timestamp,
                )
            ).first()
            if existing is not None:
                return {c.name: getattr(existing, c.name) for c in existing.__table__.columns}
            row = VideoTranscript(
                video_id=video_id,
                language=language_value,
                source=source_value,
                text=text,
                segments=list(segments) if segments is not None else None,
                captured_at=timestamp,
                created_at=to_utc(self._clock()),
            )
            session.add(row)
            session.flush()
            return {c.name: getattr(row, c.name) for c in row.__table__.columns}

    @staticmethod
    def text_hash(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()


__all__ = ["TranscriptStore"]
